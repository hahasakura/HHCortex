"""Preview repository build tests."""

from __future__ import annotations

import io
import os
import urllib.parse
import zipfile

from test_preview_support import FakeRequest, preview_service, write_fixture

from hhcortex.domain import constants, models
from hhcortex.domain.repository_preview import (
    repository_preview_build_artifact,
    repository_preview_site_dir,
    run_built_preview_source,
    run_repository_preview_build,
)
from hhcortex.preview import (
    ErrNoFrontendRepositories,
    inspect_repository_build,
    rewrite_repository_picker,
)


async def test_repository_preview_serves_and_downloads_both_sites(tmp_path) -> None:
    workspace = str(tmp_path / "workspace")
    os.makedirs(workspace, exist_ok=True)
    async with preview_service() as (svc, st):
        run = models.Run(
            id="multi-repo-preview",
            status="waiting",
            workflow_snapshot=models.WorkflowDefinition(
                preview=models.PreviewContract(
                    enabled=True,
                    source_path="dist",
                    index_file="public build/start.html",
                    spa_fallback=True,
                )
            ),
            repositories=[
                models.RepositoryContext(name="Inventory API", workspace_dir="api"),
                models.RepositoryContext(name="Storefront", workspace_dir="shop"),
                models.RepositoryContext(name="Tools <Admin>", workspace_dir="admin"),
            ],
            nodes={
                constants.PreviewBuildNodeID: models.NodeRun(
                    node_id=constants.PreviewBuildNodeID, status="succeeded", attempt=2
                )
            },
        )
        plan = run_repository_preview_build(run, 2)
        assert plan is not None
        shop = repository_preview_site_dir(1)
        admin = repository_preview_site_dir(2)
        write_fixture(workspace, "api/go.mod", "module example.com/api")
        write_fixture(workspace, "api/package.json", '{"scripts":{"test":"vitest run"}}')
        write_fixture(workspace, "shop/package.json", '{"devDependencies":{"vite":"1"}}')
        write_fixture(workspace, "admin/frontend/index.html", "<html>source</html>")
        write_fixture(workspace, "dist/index.html", "<html>legacy site</html>")
        build = inspect_repository_build(workspace, plan)
        source = plan.source_path
        index = plan.index_file
        write_fixture(
            workspace,
            f"{source}/{shop}/{index}",
            '<html><head><script src="/assets/app.js"></script></head><body>shop</body></html>',
        )
        try:
            build.publish_index()
        except ValueError as exc:
            assert "Tools <Admin>" in str(exc)
        else:
            raise AssertionError("a missing frontend must fail by repository")
        write_fixture(
            workspace,
            f"{source}/{shop}/assets/app.js",
            'history.pushState(null,"","/cart"); const logo = "/assets/shop.png";',
        )
        write_fixture(
            workspace,
            f"{source}/{admin}/{index}",
            '<html><head><script src="/assets/app.js"></script></head><body>admin</body></html>',
        )
        write_fixture(workspace, f"{source}/{admin}/assets/app.js", 'console.log("admin")')
        build.publish_index()
        assert run_built_preview_source(run) == "dist"

        artifact = repository_preview_build_artifact(plan)
        run.artifacts = [
            models.Artifact(
                id="multi-preview-entry",
                run_id=run.id,
                node_id=constants.PreviewBuildNodeID,
                attempt=2,
                name=artifact.name,
                path=artifact.path,
            )
        ]
        await st.runs.put_run(run)
        stored_run = await st.runs.run(run.id)
        assert stored_run is not None
        assert await svc.archive_built_preview(stored_run)
        p = await st.previews.preview_by_run(run.id)
        assert p is not None and p.source_path == plan.source_path
        await svc.archive_local(stored_run, p, workspace)
        p = await st.previews.preview_by_run(run.id)
        assert p is not None
        _session, raw_url = await svc.create_session(p, None, "https://api.example.test")
        base_url = urllib.parse.urlsplit(raw_url)
        base_path = base_url.path

        async def get(rel: str):
            req = FakeRequest("GET", raw_url + rel, headers={"Accept": "text/html"})
            return await svc.serve_http(req)

        hub = await get("")
        hub_body = hub.body.decode("utf-8")
        assert hub.status_code == 200
        assert f'<base href="{base_path}public%20build/">' in hub_body
        assert f'href="{base_path}{shop}/"' in hub_body
        assert "Tools &lt;Admin&gt;" in hub_body
        assert "Inventory API" not in hub_body
        assert "legacy site" not in hub_body

        redirect = await get(f"{shop}/public%20build/start.html?cart=1")
        assert redirect.status_code == 302
        assert redirect.headers.get("Location") == base_path + shop + "/?cart=1"

        shop_route = await get(f"{shop}/cart/")
        shop_body = shop_route.body.decode("utf-8")
        assert shop_route.status_code == 200
        assert f'src="{base_path}{shop}/assets/app.js"' in shop_body
        assert "var routed = true;" in shop_body
        assert "https://api.example.test" in shop_body

        admin_index = await get(f"{admin}/")
        admin_body = admin_index.body.decode("utf-8")
        assert admin_index.status_code == 200
        assert "<body>admin</body>" in admin_body
        assert "var routed = false;" in admin_body

        js = await get(f"{shop}/assets/app.js")
        assert js.status_code == 200
        assert base_path + shop + "/assets/shop.png" in js.body.decode("utf-8")
        admin_js = await get(f"{admin}/assets/app.js")
        assert admin_js.status_code == 200
        assert admin_js.body.decode("utf-8") == 'console.log("admin")'
        unknown = await get(repository_preview_site_dir(0) + "/")
        assert unknown.status_code == 404

        stray = FakeRequest(
            "GET",
            "https://preview.example/login?q=1",
            headers={
                "Referer": raw_url + shop + "/cart",
                "Sec-Fetch-Mode": "navigate",
                "Sec-Fetch-Site": "same-origin",
            },
        )
        target, ok = await svc.stray_navigation_target(stray)
        assert ok and target == base_path + shop + "/login?q=1"

        download = await svc.open_download(p, None)
        try:
            data = download.read()
        finally:
            download.close()
        bundle = zipfile.ZipFile(io.BytesIO(data))
        for item in (index, shop + "/assets/app.js", admin + "/assets/app.js"):
            assert item in bundle.namelist()
            if item == index:
                raw = bundle.read(item).decode("utf-8")
                assert f'href="../{shop}/public%20build/start.html"' in raw
        bundle.close()


def test_repository_picker_canonicalizes_archived_links_and_resources() -> None:
    prefix = "/preview/0123456789abcdef0123456789abcdef"
    source = (
        b'<!doctype html><html><head><link rel="stylesheet" href="/_sites.css">'
        b'<script src="/_picker.js"></script></head>\n'
        b"<body><main><a href='preview/_hhcortex-sites/1/index.html'>First</a>\n"
        b"<a href='../_hhcortex-sites/3/pages/start.html?tab=1#main'>Third</a>\n"
        b"<a href='https://other.example/_hhcortex-sites/4/'>External</a></main></body></html>"
    )
    out = rewrite_repository_picker(source, prefix, "pages/start.html").decode("utf-8")
    for want in (
        f'href="{prefix}/_sites.css"',
        f'src="{prefix}/_picker.js"',
        f'href="{prefix}/_hhcortex-sites/1/">First',
        f'href="{prefix}/_hhcortex-sites/3/?tab=1#main">Third',
        "href='https://other.example/_hhcortex-sites/4/'",
    ):
        assert want in out, f"picker missing {want!r}"


def test_repository_preview_excludes_nested_checkouts_and_old_attempts(tmp_path) -> None:
    workspace = str(tmp_path / "workspace")
    os.makedirs(workspace, exist_ok=True)
    run = models.Run(
        id="nested-preview",
        workflow_snapshot=models.WorkflowDefinition(
            preview=models.PreviewContract(enabled=True)
        ),
        repositories=[
            models.RepositoryContext(name="api"),
            models.RepositoryContext(name="ui", workspace_dir="ui"),
        ],
    )
    write_fixture(workspace, "ui/index.html", "<html>source</html>")
    old = run_repository_preview_build(run, 1)
    assert old is not None
    write_fixture(workspace, repository_preview_build_artifact(old).path, "<html>old hub</html>")
    plan = run_repository_preview_build(run, 2)
    assert plan is not None
    build = inspect_repository_build(workspace, plan)
    assert len(build.sites) == 1
    assert build.sites[0].name == "ui"
    os.remove(os.path.join(workspace, "ui", "index.html"))
    try:
        inspect_repository_build(workspace, plan)
    except ErrNoFrontendRepositories:
        pass
    else:
        raise AssertionError("an old preview was mistaken for a frontend")