# HHCortex Hermes plugin

This native Hermes Agent plugin adds `/hhcortex` controls for a project that
already has the HHCortex Hermes Skill installed:

```text
/hhcortex start <request>
/hhcortex status [slug]
/hhcortex result [slug]
/hhcortex approve [REQUIREMENT|DESIGN|REVIEW|TEST]
```

The plugin calls the project's `.hermes/skills/devflow/scripts/workflow_state.py`
contract. It stores state under `artifacts/<slug>/` and does not read or modify
`~/.hermes/config.yaml`, profile credentials, or the profile skill directory.

## Local installation

From a HHCortex checkout, validate the plugin first:

```bash
hermes plugins doctor ./local/hermes-plugin
```

For a local Hermes profile, copy the directory to the profile's plugin folder
and restart Hermes. The copy is intentionally explicit so an existing plugin
directory is never overwritten by HHCortex:

```bash
plugin_dir="${HERMES_HOME:-$HOME/.hermes}/plugins/hhcortex"
if [ -e "$plugin_dir" ]; then
  echo "Refusing to overwrite existing Hermes plugin: $plugin_dir" >&2
  exit 1
fi
mkdir -p "$(dirname "$plugin_dir")"
cp -a ./local/hermes-plugin "$plugin_dir"
```

When this repository is published, install the same directory through Hermes'
normal Git plugin flow (`hermes plugins install <owner>/<repo>`), then enable it
with `hermes plugins enable hhcortex`.

To update a published installation, use `hermes plugins update hhcortex`. To
disable it without deleting files, use `hermes plugins disable hhcortex`; to
remove it, disable it first and then run `hermes plugins remove hhcortex`.
For a local copied installation, remove only the exact directory you copied
after disabling the plugin.

Run Hermes from the project root after installing the Skill and trust it:

```bash
hhcortex skills install hermes
hermes skills trust .
hermes
```

The plugin is optional. `/devflow` remains the canonical workflow entrypoint.
