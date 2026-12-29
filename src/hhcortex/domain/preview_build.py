"""Synthetic preview build node, agent and prompt helpers."""

from __future__ import annotations

import copy

from .constants import (
    ExecutionScopeRun,
    PreviewBuildAgentID,
    PreviewBuildEdgeID,
    PreviewBuildNodeID,
)
from .models import (
    AgentDefinition,
    AgentLoopPolicy,
    ArtifactContract,
    Position,
    PreviewContract,
    WorkflowDefinition,
    WorkflowEdge,
    WorkflowNode,
)
from .preview import (
    is_preview_build_node,
    preview_contract_entry_rel,
    preview_contract_index,
    preview_contract_model_or_default,
    preview_contract_selected_executor_id,
    preview_contract_source_or_dist,
    preview_contract_static,
    preview_contract_validate,
)

PreviewBuildDescription = "系统步骤：构建可托管的静态站点并归档为预览。"


def strip_preview_build(workflow: WorkflowDefinition) -> WorkflowDefinition:
    out = copy.copy(workflow)
    out.nodes = [node for node in workflow.nodes if not is_preview_build_node(node.id)]
    out.edges = [
        edge
        for edge in workflow.edges
        if not is_preview_build_node(edge.source) and not is_preview_build_node(edge.target)
    ]
    return out


def attach_preview_build(workflow: WorkflowDefinition) -> WorkflowDefinition:
    wf = copy.copy(workflow)
    if wf.preview is not None:
        wf.preview = copy.copy(wf.preview)
    preview_contract_validate(wf.preview)
    if not preview_contract_static(wf.preview):
        return strip_preview_build(wf)
    for index, node in enumerate(wf.nodes):
        if is_preview_build_node(node.id):
            wf.nodes = list(wf.nodes)
            cloned = copy.copy(node)
            if cloned.join_rule == "":
                cloned.join_rule = "none_failed_min_one_success"
            selected = preview_contract_selected_executor_id(wf.preview)
            if cloned.executor_id != selected:
                cloned.executor_id = selected
            wf.nodes[index] = cloned
            return wf
    node = preview_build_node(wf)
    sinks = preview_success_sinks(wf)
    wf.nodes = [*wf.nodes, node]
    wf.edges = list(wf.edges)
    for index, source in enumerate(sinks):
        wf.edges.append(
            WorkflowEdge(
                id=f"{PreviewBuildEdgeID}-{index + 1}",
                source=source,
                target=node.id,
                when="success",
            )
        )
    return wf


def preview_build_node(workflow: WorkflowDefinition) -> WorkflowNode:
    contract = workflow.preview
    x, y = preview_build_position(workflow.nodes)
    return WorkflowNode(
        id=PreviewBuildNodeID,
        name="构建静态站点",
        type="agent",
        agent_id=PreviewBuildAgentID,
        executor_id=preview_contract_selected_executor_id(contract),
        execution_scope=ExecutionScopeRun,
        join_rule="none_failed_min_one_success",
        artifact_outputs=[preview_build_artifact(contract)],
        on_failure="fail",
        retry_strategy="targeted_fix",
        carry_over=["last_error"],
        max_attempts=2,
        max_reworks=1,
        position=Position(x=x, y=y),
    )


def preview_build_agent(contract: PreviewContract | None) -> AgentDefinition:
    executor_id = preview_contract_selected_executor_id(contract)
    model = ""
    if executor_id != "":
        model = preview_contract_model_or_default(contract)
    return AgentDefinition(
        id=PreviewBuildAgentID,
        name="构建静态站点",
        description=PreviewBuildDescription,
        executor_id=executor_id,
        model=model,
        prompt=preview_build_prompt(contract),
        artifact_outputs=[preview_build_artifact(contract)],
        loop=AgentLoopPolicy(
            enabled=True,
            max_iterations=2,
            exit_condition="all_gates_pass",
            on_exhausted="fail",
        ),
    )


def preview_build_artifact(contract: PreviewContract | None) -> ArtifactContract:
    return ArtifactContract(
        name="frontend-preview",
        path=preview_contract_entry_rel(contract),
        required=True,
    )


def preview_build_prompt(contract: PreviewContract | None) -> str:
    source = preview_contract_source_or_dist(contract)
    index = preview_contract_index(contract)
    entry = preview_contract_entry_rel(contract)
    return (
        "把当前工作区里的前端应用打成可独立托管的静态站点，不要让用户再手写构建脚本。\n\n"
        "这是 AgentFlow 在 LOOP 勾选「前端预览」后自动追加的构建步骤。工作区可能包含一个或多个代码仓库子目录，"
        "上游节点已经完成实现与测试。构建完成后平台会打包静态目录并删除工作区。\n\n"
        "### 步骤\n\n"
        "1. 识别前端工程（package.json、vite、webpack、rspack、next 静态导出等）。\n"
        "2. 若工作区没有前端工程（无 Vite/webpack/Next 等配置、无前端依赖的 package.json、无 index.html），"
        "不要另起项目或手写预览页，不要创建 `" + source + "/" + index + "`，直接说明原因并结束。\n"
        "3. 安装依赖并执行生产构建，不要启动开发服务器。\n"
        "4. 生产构建必须使用相对资源根：Vite 设 `base: './'`，webpack/rspack 设 `publicPath: 'auto'` 或 `'./'`，"
        "禁止 `base: '/'` 或把资源写死成网站根路径。\n"
        "5. 不要依赖开发服务器；预览打开时用户可配置后端地址，网关会拦截 fetch/XHR 转到该地址，"
        "不要为了预览另写一套绝对 API。\n"
        "6. 把最终可浏览的静态文件放到工作区根目录 `" + source + "/`，入口文件必须是 `" + index + "`；"
        "若产物落在仓库子目录内，复制或同步到工作区根的 `" + source + "/`。\n"
        "7. 不要修改 git remote，不要提交无关文件；构建失败时根据日志只修复失败项后重试。\n\n"
        "### 完成标准\n\n"
        "- 静态站点入口 `" + entry + "` 必须存在、可被直接打开，且同目录包含页面引用的 JS/CSS/资源。\n"
        "- 入口和 chunk 的资源地址必须是相对路径（`./assets/...`），不能依赖网站根 `/assets/`。\n"
        "- 不要留下需要 `npm run dev` 才能访问的开发服务器。\n\n"
        "### 禁止\n\n"
        "- 只使用现有仓库，不要另起无关项目。\n"
        "- 禁止在非前端仓库里编造静态站点来满足产物契约。\n"
        "- 不要把源码、node_modules 或 .git 拷进 " + source + "。\n"
    )


def preview_success_sinks(workflow: WorkflowDefinition) -> list[str]:
    outgoing: set[str] = set()
    for edge in workflow.edges:
        when = (edge.when or "").strip()
        if when != "" and when.casefold() != "success":
            continue
        outgoing.add(edge.source)
    return [node.id for node in workflow.nodes if node.id not in outgoing]


def preview_build_position(nodes: list[WorkflowNode]) -> tuple[float, float]:
    if not nodes:
        return 110, 120
    max_x, max_y = nodes[0].position.x, nodes[0].position.y
    for node in nodes[1:]:
        max_x = max(max_x, node.position.x)
        max_y = max(max_y, node.position.y)
    return max_x + 280, max_y


__all__ = [
    "PreviewBuildDescription",
    "attach_preview_build",
    "preview_build_agent",
    "preview_build_artifact",
    "preview_build_node",
    "preview_build_position",
    "preview_build_prompt",
    "preview_success_sinks",
    "strip_preview_build",
]