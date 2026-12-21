"""
The enterprise pack, checked offline: enterprise/adk_agent (read as source,
google-adk is not installed in CI) and the Cloud Run manifests in
deploy/gcp. The agent itself was built and run against a live Toolbox with
requirements-adk.txt (see enterprise/adk_agent/README.md).
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
import yaml

from eo_brain.agent.brain import JOB_TOOLS, TOOL_SPECS
from eo_brain.agent.skills import parse_skill_file
from eo_brain.agent.toolbox_client import CATALOG_QUERIES

REPO = Path(__file__).resolve().parents[2]
ADK_DIR = REPO / "enterprise" / "adk_agent"
AGENT_FILE = ADK_DIR / "agent.py"
TREE = ast.parse(AGENT_FILE.read_text(), filename=str(AGENT_FILE))
GCP = REPO / "deploy" / "gcp"


def top_level_assignments():
    out = {}
    for node in TREE.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    out[target.id] = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            out[node.target.id] = node.value
    return out


ASSIGNED = top_level_assignments()
FUNCTIONS = {n.name: n for n in TREE.body if isinstance(n, ast.FunctionDef)}


def constant(name):
    value = ASSIGNED[name]
    if isinstance(value, ast.Call) and getattr(value.func, "id", "") == "frozenset":
        return frozenset(ast.literal_eval(value.args[0]))
    return ast.literal_eval(value)


def keywords(call: ast.Call):
    return {k.arg: k.value for k in call.keywords}


def call_named(name):
    calls = [n for n in ast.walk(TREE) if isinstance(n, ast.Call) and getattr(n.func, "id", None) == name]
    assert len(calls) == 1, (name, len(calls))
    return calls[0]


# -- enterprise/adk_agent --

def test_imports_only_adk_and_the_standard_library():
    third_party = set()
    for node in ast.walk(TREE):
        if isinstance(node, ast.ImportFrom) and node.level == 0:
            third_party.add(node.module.split(".")[0])
        elif isinstance(node, ast.Import):
            third_party.update(a.name.split(".")[0] for a in node.names)
    assert "eo_brain" not in third_party  # it wires the repository's files and endpoints, no backend code
    assert third_party <= {"__future__", "json", "logging", "os", "threading", "time", "datetime", "pathlib",
                           "typing", "urllib", "google"}, third_party


def test_adk_names_it_loads():
    imported = {(n.module, a.name) for n in ast.walk(TREE) if isinstance(n, ast.ImportFrom) for a in n.names}
    assert {
        ("google.adk.agents", "Agent"), ("google.adk.apps", "App"), ("google.adk.skills", "load_skill_from_dir"),
        ("google.adk.tools.mcp_tool", "McpToolset"), ("google.adk.tools.mcp_tool", "StreamableHTTPConnectionParams"),
        ("google.adk.tools.skill_toolset", "SkillToolset"), ("google.adk.tools.toolbox_toolset", "ToolboxToolset"),
    } <= imported


def test_exports_root_agent_and_app():
    assert ast.unparse(ASSIGNED["root_agent"]) == "build_root_agent()"
    app = ASSIGNED["app"]
    assert ast.unparse(app) == "App(name='adk_agent', root_agent=root_agent)"
    assert (ADK_DIR / "__init__.py").read_text().strip() == "from . import agent"


def test_root_agent_composition():
    agent = keywords(call_named("Agent"))
    assert ast.unparse(agent["model"]) == "model_id()"
    assert ast.unparse(agent["static_instruction"]) == "STATIC_INSTRUCTION"
    assert ast.unparse(agent["instruction"]) == "DYNAMIC_INSTRUCTION"
    assert ast.unparse(agent["tools"]) == "[skill_toolset(), toolbox_toolset(), eo_brain_toolset()]"
    assert {k: ast.unparse(v) for k, v in agent.items() if k.endswith("callback")} == {
        "before_agent_callback": "before_agent", "before_tool_callback": "before_tool",
        "after_tool_callback": "after_tool"}
    assert "{today_utc?}" in constant("DYNAMIC_INSTRUCTION")
    assert constant("TODAY_KEY") == "today_utc"
    assert "{" not in constant("STATIC_INSTRUCTION")  # the cacheable prefix has no state templating


def test_callbacks_have_the_parameter_names_adk_passes():
    params = {name: [a.arg for a in FUNCTIONS[name].args.args] for name in ("before_agent", "before_tool", "after_tool")}
    assert params == {"before_agent": ["callback_context"], "before_tool": ["tool", "args", "tool_context"],
                      "after_tool": ["tool", "args", "tool_context", "tool_response"]}


def test_the_guard_uses_invocation_scoped_state_and_the_backend_job_tools():
    assert constant("NEEDS_USER_KEY").startswith("temp:")
    assert constant("JOB_TOOLS") == JOB_TOOLS


def test_skills_come_from_the_backend_folder():
    assert ast.unparse(ASSIGNED["SKILLS_DIR"]) == "REPO_ROOT / 'backend' / 'eo_brain' / 'skills'"
    assert ast.unparse(ASSIGNED["REPO_ROOT"]) == "Path(__file__).resolve().parents[2]"
    skills_dir = AGENT_FILE.resolve().parents[2] / "backend" / "eo_brain" / "skills"
    folders = sorted(p for p in skills_dir.iterdir() if (p / "SKILL.md").is_file())
    assert [p.name for p in folders] == ["eo-analysis-launch", "eo-coverage-diagnostics",
                                         "eo-postgis-analytics", "eo-voice-briefing"]
    for folder in folders:  # load_skill_from_dir needs a frontmatter name equal to the folder
        frontmatter, _body = parse_skill_file((folder / "SKILL.md").read_text())
        assert frontmatter["name"] == folder.name
    assert constant("SKILL_TOOLS") == ["list_skills", "load_skill", "load_skill_resource"]  # no scripts


def test_toolsets_point_at_the_catalog_and_the_mcp_endpoint():
    assert constant("TOOLBOX_TOOLSET") == "eo-readonly-analytics"
    toolsets = {d["name"]: d["tools"] for d in yaml.safe_load_all((REPO / "mcp-toolbox" / "tools.yaml").read_text())
                if d and d.get("kind") == "toolset"}
    assert toolsets[constant("TOOLBOX_TOOLSET")] == list(CATALOG_QUERIES)
    served = {t.name for t in TOOL_SPECS}
    assert set(constant("EO_BRAIN_TOOLS")) <= served
    assert "run_catalog_query" not in constant("EO_BRAIN_TOOLS")  # Toolbox serves those queries directly
    static = constant("STATIC_INSTRUCTION")
    assert all(name in static for name in CATALOG_QUERIES)
    assert all(name in static for name in ("launch_analysis", "get_job_status", "load_existing_analysis",
                                           "query_database", "needs_user"))


def test_model_id_comes_from_the_environment():
    source = ast.unparse(FUNCTIONS["model_id"])
    assert "os.environ.get('GEMINI_MODEL'" in source
    assert not re.search(r"['\"]gemini-[0-9]", AGENT_FILE.read_text())  # no hard-coded model id


def test_adk_dependencies_stay_out_of_the_app_and_ci():
    pinned = [line for line in (ADK_DIR / "requirements-adk.txt").read_text().splitlines()
              if line.strip() and not line.startswith("#")]
    assert pinned == ["google-adk[toolbox,mcp]==2.17.1"]
    for name in ("requirements.txt", "requirements-ci.txt"):
        text = (REPO / name).read_text().lower()
        assert "google-adk" not in text and "toolbox" not in text, name
    assert (ADK_DIR / "README.md").is_file()


# -- deploy/gcp --

def manifest(name):
    doc = yaml.safe_load((GCP / name).read_text())
    assert (doc["apiVersion"], doc["kind"]) == ("serving.knative.dev/v1", "Service")
    return doc


def container(doc):
    [c] = doc["spec"]["template"]["spec"]["containers"]
    return c


def test_toolbox_service_is_internal_and_reads_the_catalog_secret():
    doc = manifest("cloudrun-toolbox.yaml")
    assert doc["metadata"]["annotations"]["run.googleapis.com/ingress"] == "internal"
    template = doc["spec"]["template"]
    assert template["metadata"]["annotations"]["run.googleapis.com/vpc-access-egress"] == "private-ranges-only"
    c = container(doc)
    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["toolbox"]
    assert c["image"] == compose["image"].split(":-", 1)[1].rstrip("}")  # the same pinned image
    config = next(a for a in c["args"] if a.startswith("--config="))[len("--config="):]
    [mount] = c["volumeMounts"]
    [volume] = template["spec"]["volumes"]
    assert volume["name"] == mount["name"] and mount["readOnly"] is True
    assert config == f"{mount['mountPath']}/{volume['secret']['items'][0]['path']}"
    assert {"--address=0.0.0.0", "--port=8080", "--disable-reload"} <= set(c["args"])
    assert c["ports"] == [{"name": "http1", "containerPort": 8080}]
    env = {e["name"]: e.get("value") for e in c["env"]}
    used = set(re.findall(r"\$\{(\w+)", (GCP / "tools.cloudsql.yaml").read_text()))
    assert used - {"AGENT_DB_NAME"} <= set(env), used - set(env)
    assert template["spec"]["serviceAccountName"].startswith("eo-brain-toolbox@")
    assert env["AGENT_DB_IAM_USER"] == "eo-brain-toolbox@${PROJECT_ID}.iam"  # the same account, as an IAM user


def test_api_service_keeps_secrets_in_secret_manager_and_calls_toolbox_with_id_tokens():
    doc = manifest("cloudrun-api.yaml")
    assert doc["metadata"]["annotations"]["run.googleapis.com/ingress"] == "internal-and-cloud-load-balancing"
    annotations = doc["spec"]["template"]["metadata"]["annotations"]
    assert annotations["run.googleapis.com/vpc-access-egress"] == "all-traffic"  # reaches the internal toolbox
    env = {e["name"]: e for e in container(doc)["env"]}
    for name in ("GEMINI_API_KEY", "DATABASE_URL", "AGENT_DATABASE_URL"):
        assert "value" not in env[name] and env[name]["valueFrom"]["secretKeyRef"]["key"] == "latest", name
    assert env["MCP_TOOLBOX_AUTH"]["value"] == "id_token"
    assert env["MCP_TOOLBOX_TOOLSET"]["value"] == "eo-readonly-analytics"
    assert not any(re.search(r"gemini-[0-9]", str(e.get("value", ""))) for e in env.values())


@pytest.mark.parametrize("name", ["cloudrun-toolbox.yaml", "cloudrun-api.yaml", "tools.cloudsql.yaml"])
def test_deploy_files_hold_no_secret_values(name):
    text = (GCP / name).read_text()
    assert not re.search(r"(?i)(password|api_key)[ \t]*[:=][ \t]*['\"]?[A-Za-z0-9_\-]{8,}", text)
    assert "AIza" not in text and "postgresql://" not in text
