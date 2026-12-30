"""Domain entity models.

Field names are snake_case attributes, wire names follow the documented JSON names, and absent default values are omitted. Behavioural helpers live in sibling modules.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
from dataclasses import dataclass, field
from typing import Any

from hhcortex.gofmt import go_quote as _go_quote


class _JSONDecodeError(ValueError):
    pass

_ZERO_TIME_WIRE = "0001-01-01T00:00:00Z"


def _wire_time(value: dt.datetime | None) -> str:
    if value is None or value.year <= 1:
        return _ZERO_TIME_WIRE
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    text = value.strftime("%Y-%m-%dT%H:%M:%S")
    if value.microsecond:
        text += f".{value.microsecond:06d}".rstrip("0")
    return text + "Z"


def _wire_time_opt(value: dt.datetime | None) -> str | None:
    if value is None or value.year <= 1:
        return None
    return _wire_time(value)


def _parse_time(value: Any) -> dt.datetime | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value
    if not isinstance(value, str):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type time.Time")
    text = value.strip()
    if not text or text.startswith("0001-01-01T00:00:00"):
        return None
    normalized = text.replace("Z", "+00:00")
    try:
        parsed = dt.datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise _JSONDecodeError(f"cannot parse time {text!r}: {exc}") from exc
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(dt.UTC).replace(tzinfo=None)
    return parsed


def _wire_bytes(value: bytes | None) -> str | None:
    if value is None:
        return None
    return base64.b64encode(bytes(value)).decode("ascii")


def _parse_bytes(value: Any) -> bytes | None:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        return bytes(value)
    if not isinstance(value, str):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type []byte")
    try:
        return base64.b64decode(value.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise _JSONDecodeError("illegal base64 data") from exc


def _wire_raw(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (bytes, bytearray)):
        try:
            return json.loads(bytes(value).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _wire_any(value: Any) -> Any:
    return value


def _copy_raw(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.loads(json.dumps(value))
    return value


def _has_raw(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, (str, bytes, bytearray)):
        return len(value) > 0
    return True


def _wire_pair(value: Any) -> list[str]:
    if value is None:
        return ["", ""]
    out = [str(x) for x in value]
    while len(out) < 2:
        out.append("")
    return out[:2]


def _dec_pair(value: Any) -> list[str]:
    if value is None:
        return ["", ""]
    if not isinstance(value, list):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type [2]string")
    out = ["", ""]
    for idx, item in enumerate(value[:2]):
        out[idx] = _dec_string(item)
    return out


def _dec_string(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type string")


def _dec_opt_string(value: Any) -> str | None:
    if value is None:
        return None
    return _dec_string(value)


def _dec_bool(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, bool):
        return value
    raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type bool")


def _dec_opt_bool(value: Any) -> bool | None:
    if value is None:
        return None
    return _dec_bool(value)


def _dec_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type int")
    return value


def _dec_opt_int(value: Any) -> int | None:
    if value is None:
        return None
    return _dec_int(value)


def _dec_float(value: Any) -> float:
    if value is None:
        return 0.0
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type float64")
    return float(value)


def _dec_opt_float(value: Any) -> float | None:
    if value is None:
        return None
    return _dec_float(value)


def _dec_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type array")
    return value


def _dec_dict(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type map")
    return value


def _dec_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type []string")
    return [_dec_string(x) for x in value]


def _dec_opt_str_list(value: Any) -> list[str] | None:
    if value is None:
        return None
    return _dec_str_list(value)


def _dec_int_list(value: Any) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type []int64")
    return [_dec_int(x) for x in value]


def _dec_float_list(value: Any) -> list[float]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type []float64")
    return [_dec_float(x) for x in value]


def _dec_route_values(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [_dec_string(x) for x in value]
    raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type RouteValues")


def _dec_struct(cls: Any, value: Any) -> Any:
    if value is None:
        return cls()
    if isinstance(value, dict):
        return cls.from_wire(value)
    raise _JSONDecodeError(f"cannot unmarshal {type(value).__name__} into Go value of type struct")


def _dec_opt_struct(cls: Any, value: Any) -> Any:
    if value is None:
        return None
    return _dec_struct(cls, value)


def _dec_opt_struct_list(cls: Any, value: Any) -> list[Any] | None:
    if value is None:
        return None
    return [_dec_struct(cls, x) for x in _dec_list(value)]


def _dec_opt_map(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    return dict(_dec_dict(value))


def _dec_opt_str_map(value: Any) -> dict[str, str] | None:
    if value is None:
        return None
    return _dec_str_map(value)


def _dec_str_map(value: Any) -> dict[str, str]:
    return {str(k): _dec_string(v) for k, v in _dec_dict(value).items()}


def _dec_int_map(value: Any) -> dict[str, int]:
    return {str(k): _dec_int(v) for k, v in _dec_dict(value).items()}


def _dec_bool_map(value: Any) -> dict[str, bool]:
    return {str(k): _dec_bool(v) for k, v in _dec_dict(value).items()}


def _dec_any_map(value: Any) -> dict[str, Any]:
    return {str(k): v for k, v in _dec_dict(value).items()}


def _dec_str_list_map(value: Any) -> dict[str, list[str]]:
    return {str(k): _dec_str_list(v) for k, v in _dec_dict(value).items()}


def _dec_bytes_map(value: Any) -> dict[str, bytes | None]:
    return {str(k): _parse_bytes(v) for k, v in _dec_dict(value).items()}


def _dec_bytes_grid(value: Any) -> dict[str, dict[str, bytes | None]]:
    return {str(k): _dec_bytes_map(v) for k, v in _dec_dict(value).items()}


def _dec_struct_map(cls: Any, value: Any, pointer: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in _dec_dict(value).items():
        if pointer:
            out[str(k)] = _dec_opt_struct(cls, v)
        else:
            out[str(k)] = _dec_struct(cls, v)
    return out


def _dec_struct_list_map(cls: Any, value: Any) -> dict[str, list[Any]]:
    return {str(k): [_dec_struct(cls, x) for x in _dec_list(v)] for k, v in _dec_dict(value).items()}


def _wire_struct(value: Any) -> Any:
    return value.to_wire() if value is not None else None


def _wire_struct_list(values: Any) -> list[Any]:
    if values is None:
        return []
    return [item.to_wire() if item is not None else None for item in values]


def _get(data: dict[str, Any], key: str) -> Any:
    if key in data:
        return data[key]
    folded = key.lower()
    for name, value in data.items():
        if name.lower() == folded:
            return value
    return None


_CLASS_DEFAULTS: dict[str, Any] = {}


@dataclass
class AINotificationContent:
    title: str = ""
    summary: str = ""
    body: str = ""
    simulated: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['title'] = self.title
        out['summary'] = self.summary
        out['body'] = self.body
        if self.simulated: out['simulated'] = self.simulated
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AINotificationContent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AINotificationContent")
        obj = cls(
            title=_dec_string(_get(data, 'title')),
            summary=_dec_string(_get(data, 'summary')),
            body=_dec_string(_get(data, 'body')),
            simulated=_dec_bool(_get(data, 'simulated')),
        )
        return obj


@dataclass
class APIToken:
    id: str = ""
    user_id: int = 0
    name: str = ""
    prefix: str = ""
    token_hash: str = ""
    sealed_token: str = ""
    retrievable: bool = False
    last_used_at: dt.datetime | None = None
    expires_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    revoked_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['userId'] = self.user_id
        out['name'] = self.name
        out['prefix'] = self.prefix
        if self.retrievable: out['retrievable'] = self.retrievable
        if self.last_used_at is not None: out['lastUsedAt'] = _wire_time_opt(self.last_used_at)
        if self.expires_at is not None: out['expiresAt'] = _wire_time_opt(self.expires_at)
        out['createdAt'] = _wire_time(self.created_at)
        if self.revoked_at is not None: out['revokedAt'] = _wire_time_opt(self.revoked_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> APIToken:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type APIToken")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            user_id=_dec_int(_get(data, 'userId')),
            name=_dec_string(_get(data, 'name')),
            prefix=_dec_string(_get(data, 'prefix')),
            retrievable=_dec_bool(_get(data, 'retrievable')),
            last_used_at=_parse_time(_get(data, 'lastUsedAt')),
            expires_at=_parse_time(_get(data, 'expiresAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            revoked_at=_parse_time(_get(data, 'revokedAt')),
        )
        return obj


@dataclass
class AdapterDescriptor:
    id: str = ""
    spec_version: str = ""
    executor_kinds: list[str] = field(default_factory=list)
    native_protocols: list[str] = field(default_factory=list)
    capabilities: list[str] = field(default_factory=list)
    raw_event_policy: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['specVersion'] = self.spec_version
        out['executorKinds'] = list(self.executor_kinds)
        out['nativeProtocols'] = list(self.native_protocols)
        out['capabilities'] = list(self.capabilities)
        out['rawEventPolicy'] = self.raw_event_policy
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AdapterDescriptor:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AdapterDescriptor")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            spec_version=_dec_string(_get(data, 'specVersion')),
            executor_kinds=_dec_str_list(_get(data, 'executorKinds')),
            native_protocols=_dec_str_list(_get(data, 'nativeProtocols')),
            capabilities=_dec_str_list(_get(data, 'capabilities')),
            raw_event_policy=_dec_string(_get(data, 'rawEventPolicy')),
        )
        return obj


@dataclass
class AgentAssetBundle:
    rules: list[RuleDefinition] = field(default_factory=list)
    skills: list[SkillDefinition] = field(default_factory=list)
    mcp_servers: list[MCPServerDefinition] = field(default_factory=list)
    skill_files: dict[str, dict[str, bytes | None]] = field(default_factory=dict)
    mcp_files: dict[str, dict[str, bytes | None]] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['rules'] = _wire_struct_list(self.rules)
        out['skills'] = _wire_struct_list(self.skills)
        out['mcpServers'] = _wire_struct_list(self.mcp_servers)
        if self.skill_files: out['skillFiles'] = ({k: {k2: _wire_bytes(b) for k2, b in vv.items()} for k, vv in self.skill_files.items()} if self.skill_files is not None else None)
        if self.mcp_files: out['mcpFiles'] = ({k: {k2: _wire_bytes(b) for k2, b in vv.items()} for k, vv in self.mcp_files.items()} if self.mcp_files is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AgentAssetBundle:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AgentAssetBundle")
        obj = cls(
            rules=[_dec_struct(RuleDefinition, x) for x in _dec_list(_get(data, 'rules'))],
            skills=[_dec_struct(SkillDefinition, x) for x in _dec_list(_get(data, 'skills'))],
            mcp_servers=[_dec_struct(MCPServerDefinition, x) for x in _dec_list(_get(data, 'mcpServers'))],
            skill_files=_dec_bytes_grid(_get(data, 'skillFiles')),
            mcp_files=_dec_bytes_grid(_get(data, 'mcpFiles')),
        )
        return obj


@dataclass
class AgentCLICredential:
    api_key: str = ""
    api_key_configured: bool = False
    base_url: str = ""
    protocol: str = ""
    models: list[CLIModel] = field(default_factory=list)
    models_customized: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.api_key != "": out['apiKey'] = self.api_key
        if self.api_key_configured: out['apiKeyConfigured'] = self.api_key_configured
        if self.base_url != "": out['baseUrl'] = self.base_url
        if self.protocol != "": out['protocol'] = self.protocol
        if self.models: out['models'] = _wire_struct_list(self.models)
        if self.models_customized: out['modelsCustomized'] = self.models_customized
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AgentCLICredential:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AgentCLICredential")
        obj = cls(
            api_key=_dec_string(_get(data, 'apiKey')),
            api_key_configured=_dec_bool(_get(data, 'apiKeyConfigured')),
            base_url=_dec_string(_get(data, 'baseUrl')),
            protocol=_dec_string(_get(data, 'protocol')),
            models=[_dec_struct(CLIModel, x) for x in _dec_list(_get(data, 'models'))],
            models_customized=_dec_bool(_get(data, 'modelsCustomized')),
        )
        return obj


@dataclass
class AgentLoopPolicy:
    enabled: bool = False
    max_iterations: int = 0
    exit_condition: str = ""
    on_exhausted: str = ""
    feedback_prompt: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['enabled'] = self.enabled
        out['maxIterations'] = self.max_iterations
        out['exitCondition'] = self.exit_condition
        out['onExhausted'] = self.on_exhausted
        if self.feedback_prompt != "": out['feedbackPrompt'] = self.feedback_prompt
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AgentLoopPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AgentLoopPolicy")
        obj = cls(
            enabled=_dec_bool(_get(data, 'enabled')),
            max_iterations=_dec_int(_get(data, 'maxIterations')),
            exit_condition=_dec_string(_get(data, 'exitCondition')),
            on_exhausted=_dec_string(_get(data, 'onExhausted')),
            feedback_prompt=_dec_string(_get(data, 'feedbackPrompt')),
        )
        return obj


@dataclass
class AgentDefinition:
    id: str = ""
    name: str = ""
    version: int = 0
    project_id: str = ""
    shared: bool = False
    description: str = ""
    prompt: str = ""
    rules: list[str] = field(default_factory=list)
    skills: list[str] = field(default_factory=list)
    mcp_servers: list[str] = field(default_factory=list)
    platform_mcp: bool = False
    knowledge_base: bool = False
    hooks: list[AgentHook] = field(default_factory=list)
    execution_runner_id: str = ""
    executor_id: str = ""
    model: str = ""
    effort: str = ""
    loop: AgentLoopPolicy = field(default_factory=AgentLoopPolicy)
    interventions: list[HumanInterventionPoint] = field(default_factory=list)
    artifact_outputs: list[ArtifactContract] = field(default_factory=list)
    verification: list[VerificationGate] = field(default_factory=list)
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['version'] = self.version
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        out['description'] = self.description
        if self.prompt != "": out['prompt'] = self.prompt
        out['rules'] = list(self.rules)
        out['skills'] = list(self.skills)
        out['mcpServers'] = list(self.mcp_servers)
        if self.platform_mcp: out['platformMcp'] = self.platform_mcp
        if self.knowledge_base: out['knowledgeBase'] = self.knowledge_base
        if self.hooks: out['hooks'] = _wire_struct_list(self.hooks)
        if self.execution_runner_id != "": out['executionRunnerId'] = self.execution_runner_id
        if self.executor_id != "": out['executorId'] = self.executor_id
        if self.model != "": out['model'] = self.model
        if self.effort != "": out['effort'] = self.effort
        out['loop'] = _wire_struct(self.loop)
        if self.interventions: out['interventions'] = _wire_struct_list(self.interventions)
        if self.artifact_outputs: out['artifactOutputs'] = _wire_struct_list(self.artifact_outputs)
        out['verification'] = _wire_struct_list(self.verification)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AgentDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AgentDefinition")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            version=_dec_int(_get(data, 'version')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            description=_dec_string(_get(data, 'description')),
            prompt=_dec_string(_get(data, 'prompt')),
            rules=_dec_str_list(_get(data, 'rules')),
            skills=_dec_str_list(_get(data, 'skills')),
            mcp_servers=_dec_str_list(_get(data, 'mcpServers')),
            platform_mcp=_dec_bool(_get(data, 'platformMcp')),
            knowledge_base=_dec_bool(_get(data, 'knowledgeBase')),
            hooks=[_dec_struct(AgentHook, x) for x in _dec_list(_get(data, 'hooks'))],
            execution_runner_id=_dec_string(_get(data, 'executionRunnerId')),
            executor_id=_dec_string(_get(data, 'executorId')),
            model=_dec_string(_get(data, 'model')),
            effort=_dec_string(_get(data, 'effort')),
            loop=_dec_struct(AgentLoopPolicy, _get(data, 'loop')),
            interventions=[_dec_struct(HumanInterventionPoint, x) for x in _dec_list(_get(data, 'interventions'))],
            artifact_outputs=[_dec_struct(ArtifactContract, x) for x in _dec_list(_get(data, 'artifactOutputs'))],
            verification=[_dec_struct(VerificationGate, x) for x in _dec_list(_get(data, 'verification'))],
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class AgentHook:
    id: str = ""
    name: str = ""
    event: str = ""
    matcher: str = ""
    language: str = ""
    script: str = ""
    timeout_sec: int = 0
    execution_scope: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['event'] = self.event
        if self.matcher != "": out['matcher'] = self.matcher
        out['language'] = self.language
        out['script'] = self.script
        out['timeoutSec'] = self.timeout_sec
        if self.execution_scope != "": out['executionScope'] = self.execution_scope
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AgentHook:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AgentHook")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            event=_dec_string(_get(data, 'event')),
            matcher=_dec_string(_get(data, 'matcher')),
            language=_dec_string(_get(data, 'language')),
            script=_dec_string(_get(data, 'script')),
            timeout_sec=_dec_int(_get(data, 'timeoutSec')),
            execution_scope=_dec_string(_get(data, 'executionScope')),
        )
        return obj


@dataclass
class AnalyticsSessionUsage:
    tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reported_replies: int = 0
    missing_replies: int = 0
    undated_replies: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['tokens'] = self.tokens
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        out['reportedReplies'] = self.reported_replies
        out['missingReplies'] = self.missing_replies
        out['undatedReplies'] = self.undated_replies
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsSessionUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsSessionUsage")
        obj = cls(
            tokens=_dec_int(_get(data, 'tokens')),
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            reported_replies=_dec_int(_get(data, 'reportedReplies')),
            missing_replies=_dec_int(_get(data, 'missingReplies')),
            undated_replies=_dec_int(_get(data, 'undatedReplies')),
        )
        return obj


@dataclass
class AnalyticsActivity:
    sessions: int = 0
    collaborative_sessions: int = 0
    requirements: int = 0
    sop_runs: int = 0
    session_usage: AnalyticsSessionUsage = field(default_factory=AnalyticsSessionUsage)
    collaborative_usage: AnalyticsSessionUsage = field(default_factory=AnalyticsSessionUsage)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sessions'] = self.sessions
        out['collaborativeSessions'] = self.collaborative_sessions
        out['requirements'] = self.requirements
        out['sopRuns'] = self.sop_runs
        out['sessionUsage'] = _wire_struct(self.session_usage)
        out['collaborativeUsage'] = _wire_struct(self.collaborative_usage)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsActivity:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsActivity")
        obj = cls(
            sessions=_dec_int(_get(data, 'sessions')),
            collaborative_sessions=_dec_int(_get(data, 'collaborativeSessions')),
            requirements=_dec_int(_get(data, 'requirements')),
            sop_runs=_dec_int(_get(data, 'sopRuns')),
            session_usage=_dec_struct(AnalyticsSessionUsage, _get(data, 'sessionUsage')),
            collaborative_usage=_dec_struct(AnalyticsSessionUsage, _get(data, 'collaborativeUsage')),
        )
        return obj


@dataclass
class AnalyticsActivityPoint:
    sessions: int = 0
    collaborative_sessions: int = 0
    requirements: int = 0
    sop_runs: int = 0
    session_usage: AnalyticsSessionUsage = field(default_factory=AnalyticsSessionUsage)
    collaborative_usage: AnalyticsSessionUsage = field(default_factory=AnalyticsSessionUsage)
    date: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sessions'] = self.sessions
        out['collaborativeSessions'] = self.collaborative_sessions
        out['requirements'] = self.requirements
        out['sopRuns'] = self.sop_runs
        out['sessionUsage'] = _wire_struct(self.session_usage)
        out['collaborativeUsage'] = _wire_struct(self.collaborative_usage)
        out['date'] = self.date
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsActivityPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsActivityPoint")
        obj = cls(
            sessions=_dec_int(_get(data, 'sessions')),
            collaborative_sessions=_dec_int(_get(data, 'collaborativeSessions')),
            requirements=_dec_int(_get(data, 'requirements')),
            sop_runs=_dec_int(_get(data, 'sopRuns')),
            session_usage=_dec_struct(AnalyticsSessionUsage, _get(data, 'sessionUsage')),
            collaborative_usage=_dec_struct(AnalyticsSessionUsage, _get(data, 'collaborativeUsage')),
            date=_dec_string(_get(data, 'date')),
        )
        return obj


@dataclass
class AnalyticsBreakdown:
    cost_unknown_runs: int = 0
    quality_unknown_runs: int = 0
    key: str = ""
    name: str = ""
    runs: int = 0
    succeeded: int = 0
    failed: int = 0
    active: int = 0
    reworks: int = 0
    success_rate: float = 0
    average_duration_ms: int = 0
    p95_duration_ms: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    cancelled: int = 0
    cancel_rate: float = 0
    rework_rate: float = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    average_execution_duration_ms: int = 0
    p95_execution_duration_ms: int = 0
    token_share_pct: float = 0
    cost_share_pct: float = 0
    tool_calls: int = 0
    completed_issues: int = 0
    node_runs: int = 0
    retried_nodes: int = 0
    retry_rate: float = 0
    failed_nodes: int = 0
    rework_nodes: int = 0
    node_statuses: dict[str, int] = field(default_factory=dict)
    started_nodes: int = 0
    model: str = ""
    model_mix: dict[str, int] = field(default_factory=dict)
    node_count: int = 0
    node_types: dict[str, int] = field(default_factory=dict)
    category: str = ""
    versions: dict[str, int] = field(default_factory=dict)
    extra: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['costUnknownRuns'] = self.cost_unknown_runs
        out['qualityUnknownRuns'] = self.quality_unknown_runs
        out['key'] = self.key
        out['name'] = self.name
        out['runs'] = self.runs
        out['succeeded'] = self.succeeded
        out['failed'] = self.failed
        out['active'] = self.active
        out['reworks'] = self.reworks
        out['successRate'] = self.success_rate
        out['averageDurationMs'] = self.average_duration_ms
        out['p95DurationMs'] = self.p95_duration_ms
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['cancelled'] = self.cancelled
        out['cancelRate'] = self.cancel_rate
        out['reworkRate'] = self.rework_rate
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        out['averageExecutionDurationMs'] = self.average_execution_duration_ms
        out['p95ExecutionDurationMs'] = self.p95_execution_duration_ms
        out['tokenSharePct'] = self.token_share_pct
        out['costSharePct'] = self.cost_share_pct
        out['toolCalls'] = self.tool_calls
        if self.completed_issues != 0: out['completedIssues'] = self.completed_issues
        if self.node_runs != 0: out['nodeRuns'] = self.node_runs
        if self.retried_nodes != 0: out['retriedNodes'] = self.retried_nodes
        if self.retry_rate != 0: out['retryRate'] = self.retry_rate
        if self.failed_nodes != 0: out['failedNodes'] = self.failed_nodes
        if self.rework_nodes != 0: out['reworkNodes'] = self.rework_nodes
        if self.node_statuses: out['nodeStatuses'] = (dict(self.node_statuses) if self.node_statuses is not None else None)
        out['startedNodes'] = self.started_nodes
        if self.model != "": out['model'] = self.model
        if self.model_mix: out['modelMix'] = (dict(self.model_mix) if self.model_mix is not None else None)
        if self.node_count != 0: out['nodeCount'] = self.node_count
        if self.node_types: out['nodeTypes'] = (dict(self.node_types) if self.node_types is not None else None)
        if self.category != "": out['category'] = self.category
        if self.versions: out['versions'] = (dict(self.versions) if self.versions is not None else None)
        if self.extra: out['extra'] = (dict(self.extra) if self.extra is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsBreakdown:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsBreakdown")
        obj = cls(
            cost_unknown_runs=_dec_int(_get(data, 'costUnknownRuns')),
            quality_unknown_runs=_dec_int(_get(data, 'qualityUnknownRuns')),
            key=_dec_string(_get(data, 'key')),
            name=_dec_string(_get(data, 'name')),
            runs=_dec_int(_get(data, 'runs')),
            succeeded=_dec_int(_get(data, 'succeeded')),
            failed=_dec_int(_get(data, 'failed')),
            active=_dec_int(_get(data, 'active')),
            reworks=_dec_int(_get(data, 'reworks')),
            success_rate=_dec_float(_get(data, 'successRate')),
            average_duration_ms=_dec_int(_get(data, 'averageDurationMs')),
            p95_duration_ms=_dec_int(_get(data, 'p95DurationMs')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            cancelled=_dec_int(_get(data, 'cancelled')),
            cancel_rate=_dec_float(_get(data, 'cancelRate')),
            rework_rate=_dec_float(_get(data, 'reworkRate')),
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            average_execution_duration_ms=_dec_int(_get(data, 'averageExecutionDurationMs')),
            p95_execution_duration_ms=_dec_int(_get(data, 'p95ExecutionDurationMs')),
            token_share_pct=_dec_float(_get(data, 'tokenSharePct')),
            cost_share_pct=_dec_float(_get(data, 'costSharePct')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            completed_issues=_dec_int(_get(data, 'completedIssues')),
            node_runs=_dec_int(_get(data, 'nodeRuns')),
            retried_nodes=_dec_int(_get(data, 'retriedNodes')),
            retry_rate=_dec_float(_get(data, 'retryRate')),
            failed_nodes=_dec_int(_get(data, 'failedNodes')),
            rework_nodes=_dec_int(_get(data, 'reworkNodes')),
            node_statuses=_dec_int_map(_get(data, 'nodeStatuses')),
            started_nodes=_dec_int(_get(data, 'startedNodes')),
            model=_dec_string(_get(data, 'model')),
            model_mix=_dec_int_map(_get(data, 'modelMix')),
            node_count=_dec_int(_get(data, 'nodeCount')),
            node_types=_dec_int_map(_get(data, 'nodeTypes')),
            category=_dec_string(_get(data, 'category')),
            versions=_dec_int_map(_get(data, 'versions')),
            extra=_dec_str_map(_get(data, 'extra')),
        )
        return obj


@dataclass
class AnalyticsCodingOutcome:
    issues: int = 0
    with_mr: int = 0
    delivered: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['issues'] = self.issues
        out['withMr'] = self.with_mr
        out['delivered'] = self.delivered
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsCodingOutcome:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsCodingOutcome")
        obj = cls(
            issues=_dec_int(_get(data, 'issues')),
            with_mr=_dec_int(_get(data, 'withMr')),
            delivered=_dec_int(_get(data, 'delivered')),
        )
        return obj


@dataclass
class AnalyticsCoverage:
    runs_with_telemetry: int = 0
    runs_with_logs: int = 0
    adapter_events: dict[str, int] = field(default_factory=dict)
    log_levels: dict[str, int] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runsWithTelemetry'] = self.runs_with_telemetry
        out['runsWithLogs'] = self.runs_with_logs
        out['adapterEvents'] = (dict(self.adapter_events) if self.adapter_events is not None else None)
        out['logLevels'] = (dict(self.log_levels) if self.log_levels is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsCoverage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsCoverage")
        obj = cls(
            runs_with_telemetry=_dec_int(_get(data, 'runsWithTelemetry')),
            runs_with_logs=_dec_int(_get(data, 'runsWithLogs')),
            adapter_events=_dec_int_map(_get(data, 'adapterEvents')),
            log_levels=_dec_int_map(_get(data, 'logLevels')),
        )
        return obj


@dataclass
class AnalyticsSOPPerformance:
    finished_runs: int = 0
    measured_runs: int = 0
    average_execution_duration_ms: int = 0
    p95_execution_duration_ms: int = 0
    tool_calls_succeeded: int = 0
    tool_calls_failed: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['finishedRuns'] = self.finished_runs
        out['measuredRuns'] = self.measured_runs
        out['averageExecutionDurationMs'] = self.average_execution_duration_ms
        out['p95ExecutionDurationMs'] = self.p95_execution_duration_ms
        out['toolCallsSucceeded'] = self.tool_calls_succeeded
        out['toolCallsFailed'] = self.tool_calls_failed
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsSOPPerformance:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsSOPPerformance")
        obj = cls(
            finished_runs=_dec_int(_get(data, 'finishedRuns')),
            measured_runs=_dec_int(_get(data, 'measuredRuns')),
            average_execution_duration_ms=_dec_int(_get(data, 'averageExecutionDurationMs')),
            p95_execution_duration_ms=_dec_int(_get(data, 'p95ExecutionDurationMs')),
            tool_calls_succeeded=_dec_int(_get(data, 'toolCallsSucceeded')),
            tool_calls_failed=_dec_int(_get(data, 'toolCallsFailed')),
        )
        return obj


@dataclass
class AnalyticsDashboard:
    coding: AnalyticsCodingOutcome = field(default_factory=AnalyticsCodingOutcome)
    performance: AnalyticsSOPPerformance = field(default_factory=AnalyticsSOPPerformance)
    sop_runs: int = 0
    awaiting_approval_runs: int = 0
    succeeded_runs: int = 0
    failed_runs: int = 0
    human_runs: int = 0
    p95_execution_duration_ms: int = 0
    active_members: int = 0
    delivered_issues: int = 0
    sop_delivered_issues: int = 0
    vibe_delivered_issues: int = 0
    trend: list[AnalyticsDashboardPoint] = field(default_factory=list)
    human_trend: list[AnalyticsInterventionPoint] = field(default_factory=list)
    human_nodes: list[AnalyticsInterventionNode] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['coding'] = _wire_struct(self.coding)
        out['performance'] = _wire_struct(self.performance)
        out['sopRuns'] = self.sop_runs
        out['awaitingApprovalRuns'] = self.awaiting_approval_runs
        out['succeededRuns'] = self.succeeded_runs
        out['failedRuns'] = self.failed_runs
        out['humanRuns'] = self.human_runs
        out['p95ExecutionDurationMs'] = self.p95_execution_duration_ms
        out['activeMembers'] = self.active_members
        out['deliveredIssues'] = self.delivered_issues
        out['sopDeliveredIssues'] = self.sop_delivered_issues
        out['vibeDeliveredIssues'] = self.vibe_delivered_issues
        out['trend'] = _wire_struct_list(self.trend)
        out['humanTrend'] = _wire_struct_list(self.human_trend)
        out['humanNodes'] = _wire_struct_list(self.human_nodes)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsDashboard:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsDashboard")
        obj = cls(
            coding=_dec_struct(AnalyticsCodingOutcome, _get(data, 'coding')),
            performance=_dec_struct(AnalyticsSOPPerformance, _get(data, 'performance')),
            sop_runs=_dec_int(_get(data, 'sopRuns')),
            awaiting_approval_runs=_dec_int(_get(data, 'awaitingApprovalRuns')),
            succeeded_runs=_dec_int(_get(data, 'succeededRuns')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            human_runs=_dec_int(_get(data, 'humanRuns')),
            p95_execution_duration_ms=_dec_int(_get(data, 'p95ExecutionDurationMs')),
            active_members=_dec_int(_get(data, 'activeMembers')),
            delivered_issues=_dec_int(_get(data, 'deliveredIssues')),
            sop_delivered_issues=_dec_int(_get(data, 'sopDeliveredIssues')),
            vibe_delivered_issues=_dec_int(_get(data, 'vibeDeliveredIssues')),
            trend=[_dec_struct(AnalyticsDashboardPoint, x) for x in _dec_list(_get(data, 'trend'))],
            human_trend=[_dec_struct(AnalyticsInterventionPoint, x) for x in _dec_list(_get(data, 'humanTrend'))],
            human_nodes=[_dec_struct(AnalyticsInterventionNode, x) for x in _dec_list(_get(data, 'humanNodes'))],
        )
        return obj


@dataclass
class AnalyticsDashboardPoint:
    coding: AnalyticsCodingOutcome = field(default_factory=AnalyticsCodingOutcome)
    performance: AnalyticsSOPPerformance = field(default_factory=AnalyticsSOPPerformance)
    date: str = ""
    sop_runs: int = 0
    awaiting_approval_runs: int = 0
    succeeded_runs: int = 0
    failed_runs: int = 0
    human_runs: int = 0
    sop_delivered: int = 0
    vibe_delivered: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['coding'] = _wire_struct(self.coding)
        out['performance'] = _wire_struct(self.performance)
        out['date'] = self.date
        out['sopRuns'] = self.sop_runs
        out['awaitingApprovalRuns'] = self.awaiting_approval_runs
        out['succeededRuns'] = self.succeeded_runs
        out['failedRuns'] = self.failed_runs
        out['humanRuns'] = self.human_runs
        out['sopDelivered'] = self.sop_delivered
        out['vibeDelivered'] = self.vibe_delivered
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsDashboardPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsDashboardPoint")
        obj = cls(
            coding=_dec_struct(AnalyticsCodingOutcome, _get(data, 'coding')),
            performance=_dec_struct(AnalyticsSOPPerformance, _get(data, 'performance')),
            date=_dec_string(_get(data, 'date')),
            sop_runs=_dec_int(_get(data, 'sopRuns')),
            awaiting_approval_runs=_dec_int(_get(data, 'awaitingApprovalRuns')),
            succeeded_runs=_dec_int(_get(data, 'succeededRuns')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            human_runs=_dec_int(_get(data, 'humanRuns')),
            sop_delivered=_dec_int(_get(data, 'sopDelivered')),
            vibe_delivered=_dec_int(_get(data, 'vibeDelivered')),
        )
        return obj


@dataclass
class AnalyticsPhaseSamples:
    clarification: int = 0
    development: int = 0
    testing: int = 0
    inferred: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['clarification'] = self.clarification
        out['development'] = self.development
        out['testing'] = self.testing
        out['inferred'] = self.inferred
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsPhaseSamples:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsPhaseSamples")
        obj = cls(
            clarification=_dec_int(_get(data, 'clarification')),
            development=_dec_int(_get(data, 'development')),
            testing=_dec_int(_get(data, 'testing')),
            inferred=_dec_int(_get(data, 'inferred')),
        )
        return obj


@dataclass
class AnalyticsDelivery:
    issue_id: str = ""
    project_id: str = ""
    issue_number: int = 0
    external_id: str = ""
    external_iid: int = 0
    title: str = ""
    source: str = ""
    issue_url: str = ""
    workflow_id: str = ""
    workflow_name: str = ""
    run_id: str = ""
    run_status: str = ""
    awaiting_approval: bool = False
    paused: bool = False
    sop_succeeded: bool = False
    direct_delivery: bool = False
    duration_ms: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    mrurl: str = ""
    mr_project: str = ""
    mriid: int = 0
    mr_state: str = ""
    mrs: list[DeliveryMR] = field(default_factory=list)
    delivered: bool = False
    run_count: int = 0
    failed_runs: int = 0
    reworks: int = 0
    execution_duration_ms: int = 0
    cycle_duration_ms: int = 0
    clarification_duration_ms: int = 0
    development_duration_ms: int = 0
    test_duration_ms: int = 0
    clarification_started_at: dt.datetime | None = None
    development_started_at: dt.datetime | None = None
    phase_samples: AnalyticsPhaseSamples = field(default_factory=AnalyticsPhaseSamples)
    phase_evidence: list[AnalyticsPhaseEvidence] = field(default_factory=list)
    unclassified_phase_nodes: int = 0
    first_run_at: dt.datetime | None = None
    last_run_at: dt.datetime | None = None
    user_id: str = ""
    category: str = ""
    cost_known: bool = False
    lanes: list[RequirementLane] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['issueId'] = self.issue_id
        if self.project_id != "": out['projectId'] = self.project_id
        if self.issue_number != 0: out['issueNumber'] = self.issue_number
        if self.external_id != "": out['externalId'] = self.external_id
        if self.external_iid != 0: out['externalIid'] = self.external_iid
        out['title'] = self.title
        out['source'] = self.source
        if self.issue_url != "": out['issueUrl'] = self.issue_url
        out['workflowId'] = self.workflow_id
        out['workflowName'] = self.workflow_name
        out['runId'] = self.run_id
        out['runStatus'] = self.run_status
        if self.awaiting_approval: out['awaitingApproval'] = self.awaiting_approval
        if self.paused: out['paused'] = self.paused
        out['sopSucceeded'] = self.sop_succeeded
        if self.direct_delivery: out['directDelivery'] = self.direct_delivery
        out['durationMs'] = self.duration_ms
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        if self.mrurl != "": out['mrUrl'] = self.mrurl
        if self.mr_project != "": out['mrProject'] = self.mr_project
        if self.mriid != 0: out['mrIid'] = self.mriid
        if self.mr_state != "": out['mrState'] = self.mr_state
        if self.mrs: out['mrs'] = _wire_struct_list(self.mrs)
        out['delivered'] = self.delivered
        out['runCount'] = self.run_count
        out['failedRuns'] = self.failed_runs
        out['reworks'] = self.reworks
        out['executionDurationMs'] = self.execution_duration_ms
        out['cycleDurationMs'] = self.cycle_duration_ms
        out['clarificationDurationMs'] = self.clarification_duration_ms
        out['developmentDurationMs'] = self.development_duration_ms
        out['testDurationMs'] = self.test_duration_ms
        out['clarificationStartedAt'] = _wire_time(self.clarification_started_at)
        out['developmentStartedAt'] = _wire_time(self.development_started_at)
        out['phaseSamples'] = _wire_struct(self.phase_samples)
        if self.phase_evidence: out['phaseEvidence'] = _wire_struct_list(self.phase_evidence)
        out['unclassifiedPhaseNodes'] = self.unclassified_phase_nodes
        out['firstRunAt'] = _wire_time(self.first_run_at)
        out['lastRunAt'] = _wire_time(self.last_run_at)
        if self.user_id != "": out['userId'] = self.user_id
        if self.category != "": out['category'] = self.category
        out['costKnown'] = self.cost_known
        if self.lanes: out['lanes'] = _wire_struct_list(self.lanes)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsDelivery:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsDelivery")
        obj = cls(
            issue_id=_dec_string(_get(data, 'issueId')),
            project_id=_dec_string(_get(data, 'projectId')),
            issue_number=_dec_int(_get(data, 'issueNumber')),
            external_id=_dec_string(_get(data, 'externalId')),
            external_iid=_dec_int(_get(data, 'externalIid')),
            title=_dec_string(_get(data, 'title')),
            source=_dec_string(_get(data, 'source')),
            issue_url=_dec_string(_get(data, 'issueUrl')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            run_id=_dec_string(_get(data, 'runId')),
            run_status=_dec_string(_get(data, 'runStatus')),
            awaiting_approval=_dec_bool(_get(data, 'awaitingApproval')),
            paused=_dec_bool(_get(data, 'paused')),
            sop_succeeded=_dec_bool(_get(data, 'sopSucceeded')),
            direct_delivery=_dec_bool(_get(data, 'directDelivery')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            mrurl=_dec_string(_get(data, 'mrUrl')),
            mr_project=_dec_string(_get(data, 'mrProject')),
            mriid=_dec_int(_get(data, 'mrIid')),
            mr_state=_dec_string(_get(data, 'mrState')),
            mrs=[_dec_struct(DeliveryMR, x) for x in _dec_list(_get(data, 'mrs'))],
            delivered=_dec_bool(_get(data, 'delivered')),
            run_count=_dec_int(_get(data, 'runCount')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            reworks=_dec_int(_get(data, 'reworks')),
            execution_duration_ms=_dec_int(_get(data, 'executionDurationMs')),
            cycle_duration_ms=_dec_int(_get(data, 'cycleDurationMs')),
            clarification_duration_ms=_dec_int(_get(data, 'clarificationDurationMs')),
            development_duration_ms=_dec_int(_get(data, 'developmentDurationMs')),
            test_duration_ms=_dec_int(_get(data, 'testDurationMs')),
            clarification_started_at=_parse_time(_get(data, 'clarificationStartedAt')),
            development_started_at=_parse_time(_get(data, 'developmentStartedAt')),
            phase_samples=_dec_struct(AnalyticsPhaseSamples, _get(data, 'phaseSamples')),
            phase_evidence=[_dec_struct(AnalyticsPhaseEvidence, x) for x in _dec_list(_get(data, 'phaseEvidence'))],
            unclassified_phase_nodes=_dec_int(_get(data, 'unclassifiedPhaseNodes')),
            first_run_at=_parse_time(_get(data, 'firstRunAt')),
            last_run_at=_parse_time(_get(data, 'lastRunAt')),
            user_id=_dec_string(_get(data, 'userId')),
            category=_dec_string(_get(data, 'category')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
            lanes=[_dec_struct(RequirementLane, x) for x in _dec_list(_get(data, 'lanes'))],
        )
        return obj


@dataclass
class AnalyticsDeliverySummary:
    issues: int = 0
    sop_succeeded: int = 0
    direct_issues: int = 0
    direct_with_mr: int = 0
    direct_delivered: int = 0
    with_mr: int = 0
    total_mrs: int = 0
    mr_merged: int = 0
    mr_integrated: int = 0
    issues_with_merged_mr: int = 0
    delivered: int = 0
    average_duration_ms: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0
    total_cost_cny: float = 0
    completed_issues: int = 0
    average_execution_duration_ms: int = 0
    p50_execution_duration_ms: int = 0
    p95_execution_duration_ms: int = 0
    requirement_count: int = 0
    bug_fix_count: int = 0
    cost_unknown_issues: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['issues'] = self.issues
        out['sopSucceeded'] = self.sop_succeeded
        out['directIssues'] = self.direct_issues
        out['directWithMr'] = self.direct_with_mr
        out['directDelivered'] = self.direct_delivered
        out['withMr'] = self.with_mr
        out['totalMrs'] = self.total_mrs
        out['mrMerged'] = self.mr_merged
        if self.mr_integrated != 0: out['mrIntegrated'] = self.mr_integrated
        out['issuesWithMergedMr'] = self.issues_with_merged_mr
        out['delivered'] = self.delivered
        out['averageDurationMs'] = self.average_duration_ms
        out['totalTokens'] = self.total_tokens
        out['totalCostUsd'] = self.total_cost_usd
        out['totalCostCny'] = self.total_cost_cny
        out['completedIssues'] = self.completed_issues
        out['averageExecutionDurationMs'] = self.average_execution_duration_ms
        out['p50ExecutionDurationMs'] = self.p50_execution_duration_ms
        out['p95ExecutionDurationMs'] = self.p95_execution_duration_ms
        out['requirementCount'] = self.requirement_count
        out['bugFixCount'] = self.bug_fix_count
        out['costUnknownIssues'] = self.cost_unknown_issues
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsDeliverySummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsDeliverySummary")
        obj = cls(
            issues=_dec_int(_get(data, 'issues')),
            sop_succeeded=_dec_int(_get(data, 'sopSucceeded')),
            direct_issues=_dec_int(_get(data, 'directIssues')),
            direct_with_mr=_dec_int(_get(data, 'directWithMr')),
            direct_delivered=_dec_int(_get(data, 'directDelivered')),
            with_mr=_dec_int(_get(data, 'withMr')),
            total_mrs=_dec_int(_get(data, 'totalMrs')),
            mr_merged=_dec_int(_get(data, 'mrMerged')),
            mr_integrated=_dec_int(_get(data, 'mrIntegrated')),
            issues_with_merged_mr=_dec_int(_get(data, 'issuesWithMergedMr')),
            delivered=_dec_int(_get(data, 'delivered')),
            average_duration_ms=_dec_int(_get(data, 'averageDurationMs')),
            total_tokens=_dec_int(_get(data, 'totalTokens')),
            total_cost_usd=_dec_float(_get(data, 'totalCostUsd')),
            total_cost_cny=_dec_float(_get(data, 'totalCostCny')),
            completed_issues=_dec_int(_get(data, 'completedIssues')),
            average_execution_duration_ms=_dec_int(_get(data, 'averageExecutionDurationMs')),
            p50_execution_duration_ms=_dec_int(_get(data, 'p50ExecutionDurationMs')),
            p95_execution_duration_ms=_dec_int(_get(data, 'p95ExecutionDurationMs')),
            requirement_count=_dec_int(_get(data, 'requirementCount')),
            bug_fix_count=_dec_int(_get(data, 'bugFixCount')),
            cost_unknown_issues=_dec_int(_get(data, 'costUnknownIssues')),
        )
        return obj


@dataclass
class AnalyticsDemoSummary:
    covered_runs: int = 0
    covered_succeeded_runs: int = 0
    average_tokens_per_run: float = 0
    tool_calls_observed: int = 0
    tool_calls_succeeded: int = 0
    tool_calls_failed: int = 0
    tool_success_rate: float = 0
    human_interventions: int = 0
    average_human_interventions: float = 0
    automated_succeeded_runs: int = 0
    automation_rate: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['coveredRuns'] = self.covered_runs
        out['coveredSucceededRuns'] = self.covered_succeeded_runs
        out['averageTokensPerRun'] = self.average_tokens_per_run
        out['toolCallsObserved'] = self.tool_calls_observed
        out['toolCallsSucceeded'] = self.tool_calls_succeeded
        out['toolCallsFailed'] = self.tool_calls_failed
        out['toolSuccessRate'] = self.tool_success_rate
        out['humanInterventions'] = self.human_interventions
        out['averageHumanInterventions'] = self.average_human_interventions
        out['automatedSucceededRuns'] = self.automated_succeeded_runs
        out['automationRate'] = self.automation_rate
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsDemoSummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsDemoSummary")
        obj = cls(
            covered_runs=_dec_int(_get(data, 'coveredRuns')),
            covered_succeeded_runs=_dec_int(_get(data, 'coveredSucceededRuns')),
            average_tokens_per_run=_dec_float(_get(data, 'averageTokensPerRun')),
            tool_calls_observed=_dec_int(_get(data, 'toolCallsObserved')),
            tool_calls_succeeded=_dec_int(_get(data, 'toolCallsSucceeded')),
            tool_calls_failed=_dec_int(_get(data, 'toolCallsFailed')),
            tool_success_rate=_dec_float(_get(data, 'toolSuccessRate')),
            human_interventions=_dec_int(_get(data, 'humanInterventions')),
            average_human_interventions=_dec_float(_get(data, 'averageHumanInterventions')),
            automated_succeeded_runs=_dec_int(_get(data, 'automatedSucceededRuns')),
            automation_rate=_dec_float(_get(data, 'automationRate')),
        )
        return obj


@dataclass
class AnalyticsFailure:
    code: str = ""
    node_id: str = ""
    count: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['code'] = self.code
        if self.node_id != "": out['nodeId'] = self.node_id
        out['count'] = self.count
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsFailure:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsFailure")
        obj = cls(
            code=_dec_string(_get(data, 'code')),
            node_id=_dec_string(_get(data, 'nodeId')),
            count=_dec_int(_get(data, 'count')),
        )
        return obj


@dataclass
class AnalyticsFilter:
    origin: str = ""
    project_ids: list[str] | None = None
    personal_owner_id: int = 0
    project_id: str = ""
    workflow_id: str = ""
    from_: dt.datetime | None = None
    to: dt.datetime | None = None
    scope: str = ""
    include_dashboard: bool = False
    user_id: str = ""
    issue_source: str = ""
    requirements_only: bool = False
    grain: str = ""
    time_zone: str = ""
    include_evolution_replays: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Origin'] = self.origin
        out['ProjectID'] = self.project_id
        out['WorkflowID'] = self.workflow_id
        out['From'] = _wire_time(self.from_)
        out['To'] = _wire_time(self.to)
        out['Scope'] = self.scope
        out['IncludeDashboard'] = self.include_dashboard
        out['UserID'] = self.user_id
        out['IssueSource'] = self.issue_source
        out['RequirementsOnly'] = self.requirements_only
        out['Grain'] = self.grain
        out['TimeZone'] = self.time_zone
        out['IncludeEvolutionReplays'] = self.include_evolution_replays
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsFilter:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsFilter")
        obj = cls(
            origin=_dec_string(_get(data, 'Origin')),
            project_id=_dec_string(_get(data, 'ProjectID')),
            workflow_id=_dec_string(_get(data, 'WorkflowID')),
            from_=_parse_time(_get(data, 'From')),
            to=_parse_time(_get(data, 'To')),
            scope=_dec_string(_get(data, 'Scope')),
            include_dashboard=_dec_bool(_get(data, 'IncludeDashboard')),
            user_id=_dec_string(_get(data, 'UserID')),
            issue_source=_dec_string(_get(data, 'IssueSource')),
            requirements_only=_dec_bool(_get(data, 'RequirementsOnly')),
            grain=_dec_string(_get(data, 'Grain')),
            time_zone=_dec_string(_get(data, 'TimeZone')),
            include_evolution_replays=_dec_bool(_get(data, 'IncludeEvolutionReplays')),
        )
        return obj


@dataclass
class AnalyticsHumanCounts:
    approvals: int = 0
    rejections: int = 0
    retries: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['approvals'] = self.approvals
        out['rejections'] = self.rejections
        out['retries'] = self.retries
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsHumanCounts:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsHumanCounts")
        obj = cls(
            approvals=_dec_int(_get(data, 'approvals')),
            rejections=_dec_int(_get(data, 'rejections')),
            retries=_dec_int(_get(data, 'retries')),
        )
        return obj


@dataclass
class AnalyticsInterventionNode:
    key: str = ""
    name: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['key'] = self.key
        out['name'] = self.name
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsInterventionNode:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsInterventionNode")
        obj = cls(
            key=_dec_string(_get(data, 'key')),
            name=_dec_string(_get(data, 'name')),
        )
        return obj


@dataclass
class AnalyticsInterventionPoint:
    approvals: int = 0
    rejections: int = 0
    retries: int = 0
    date: str = ""
    node: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['approvals'] = self.approvals
        out['rejections'] = self.rejections
        out['retries'] = self.retries
        out['date'] = self.date
        out['node'] = self.node
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsInterventionPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsInterventionPoint")
        obj = cls(
            approvals=_dec_int(_get(data, 'approvals')),
            rejections=_dec_int(_get(data, 'rejections')),
            retries=_dec_int(_get(data, 'retries')),
            date=_dec_string(_get(data, 'date')),
            node=_dec_string(_get(data, 'node')),
        )
        return obj


@dataclass
class AnalyticsMRMerge:
    mr_project: str = ""
    mriid: int = 0
    mrurl: str = ""
    target_branch: str = ""
    issue_id: str = ""
    title: str = ""
    merged_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['mrProject'] = self.mr_project
        out['mrIid'] = self.mriid
        out['mrUrl'] = self.mrurl
        out['targetBranch'] = self.target_branch
        out['issueId'] = self.issue_id
        out['title'] = self.title
        out['mergedAt'] = _wire_time(self.merged_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsMRMerge:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsMRMerge")
        obj = cls(
            mr_project=_dec_string(_get(data, 'mrProject')),
            mriid=_dec_int(_get(data, 'mrIid')),
            mrurl=_dec_string(_get(data, 'mrUrl')),
            target_branch=_dec_string(_get(data, 'targetBranch')),
            issue_id=_dec_string(_get(data, 'issueId')),
            title=_dec_string(_get(data, 'title')),
            merged_at=_parse_time(_get(data, 'mergedAt')),
        )
        return obj


@dataclass
class AnalyticsPhaseEvidence:
    run_id: str = ""
    node_id: str = ""
    stage: str = ""
    source: str = ""
    duration_ms: int = 0
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runId'] = self.run_id
        out['nodeId'] = self.node_id
        out['stage'] = self.stage
        out['source'] = self.source
        out['durationMs'] = self.duration_ms
        out['startedAt'] = _wire_time(self.started_at)
        out['finishedAt'] = _wire_time(self.finished_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsPhaseEvidence:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsPhaseEvidence")
        obj = cls(
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            stage=_dec_string(_get(data, 'stage')),
            source=_dec_string(_get(data, 'source')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
        )
        return obj


@dataclass
class AnalyticsProjectUsage:
    project_id: str = ""
    runs: int = 0
    success: int = 0
    failed: int = 0
    tokens: int = 0
    unique_issues: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    cost_known: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['projectId'] = self.project_id
        out['runs'] = self.runs
        out['success'] = self.success
        out['failed'] = self.failed
        out['tokens'] = self.tokens
        out['uniqueIssues'] = self.unique_issues
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['costKnown'] = self.cost_known
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsProjectUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsProjectUsage")
        obj = cls(
            project_id=_dec_string(_get(data, 'projectId')),
            runs=_dec_int(_get(data, 'runs')),
            success=_dec_int(_get(data, 'success')),
            failed=_dec_int(_get(data, 'failed')),
            tokens=_dec_int(_get(data, 'tokens')),
            unique_issues=_dec_int(_get(data, 'uniqueIssues')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
        )
        return obj


@dataclass
class AnalyticsRunTrace:
    execution_duration_ms: int | None = None
    origin: str = ""
    source_id: str = ""
    workflow_name: str = ""
    project_id: str = ""
    issue_id: str = ""
    issue_source: str = ""
    external_id: str = ""
    external_url: str = ""
    workflow_task_id: str = ""
    run_id: str = ""
    trace_id: str = ""
    status: str = ""
    awaiting_approval: bool = False
    approval_steps: list[str] = field(default_factory=list)
    paused: bool = False
    duration_ms: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    cost_known: bool = False
    tool_calls: int = 0
    tool_calls_succeeded: int = 0
    tool_calls_failed: int = 0
    human_interventions: int = 0
    error_node_id: str = ""
    error_message: str = ""
    created_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.execution_duration_ms is not None: out['executionDurationMs'] = self.execution_duration_ms
        if self.origin != "": out['origin'] = self.origin
        if self.source_id != "": out['sourceId'] = self.source_id
        if self.workflow_name != "": out['workflowName'] = self.workflow_name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.issue_source != "": out['issueSource'] = self.issue_source
        if self.external_id != "": out['externalId'] = self.external_id
        if self.external_url != "": out['externalUrl'] = self.external_url
        if self.workflow_task_id != "": out['workflowTaskId'] = self.workflow_task_id
        out['runId'] = self.run_id
        out['traceId'] = self.trace_id
        out['status'] = self.status
        if self.awaiting_approval: out['awaitingApproval'] = self.awaiting_approval
        if self.approval_steps: out['approvalSteps'] = list(self.approval_steps)
        if self.paused: out['paused'] = self.paused
        out['durationMs'] = self.duration_ms
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['costKnown'] = self.cost_known
        out['toolCalls'] = self.tool_calls
        out['toolCallsSucceeded'] = self.tool_calls_succeeded
        out['toolCallsFailed'] = self.tool_calls_failed
        out['humanInterventions'] = self.human_interventions
        if self.error_node_id != "": out['errorNodeId'] = self.error_node_id
        if self.error_message != "": out['errorMessage'] = self.error_message
        out['createdAt'] = _wire_time(self.created_at)
        out['finishedAt'] = _wire_time(self.finished_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsRunTrace:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsRunTrace")
        obj = cls(
            execution_duration_ms=_dec_opt_int(_get(data, 'executionDurationMs')),
            origin=_dec_string(_get(data, 'origin')),
            source_id=_dec_string(_get(data, 'sourceId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            project_id=_dec_string(_get(data, 'projectId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            issue_source=_dec_string(_get(data, 'issueSource')),
            external_id=_dec_string(_get(data, 'externalId')),
            external_url=_dec_string(_get(data, 'externalUrl')),
            workflow_task_id=_dec_string(_get(data, 'workflowTaskId')),
            run_id=_dec_string(_get(data, 'runId')),
            trace_id=_dec_string(_get(data, 'traceId')),
            status=_dec_string(_get(data, 'status')),
            awaiting_approval=_dec_bool(_get(data, 'awaitingApproval')),
            approval_steps=_dec_str_list(_get(data, 'approvalSteps')),
            paused=_dec_bool(_get(data, 'paused')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            tool_calls_succeeded=_dec_int(_get(data, 'toolCallsSucceeded')),
            tool_calls_failed=_dec_int(_get(data, 'toolCallsFailed')),
            human_interventions=_dec_int(_get(data, 'humanInterventions')),
            error_node_id=_dec_string(_get(data, 'errorNodeId')),
            error_message=_dec_string(_get(data, 'errorMessage')),
            created_at=_parse_time(_get(data, 'createdAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
        )
        return obj


@dataclass
class AnalyticsSummary:
    external_runs: int = 0
    quality_runs: int = 0
    total_runs: int = 0
    active_runs: int = 0
    waiting_runs: int = 0
    succeeded_runs: int = 0
    failed_runs: int = 0
    cancelled_runs: int = 0
    reworked_runs: int = 0
    total_reworks: int = 0
    completion_rate: float = 0
    first_pass_rate: float = 0
    average_duration_ms: int = 0
    p50_duration_ms: int = 0
    p95_duration_ms: int = 0
    p99_duration_ms: int = 0
    total_tokens: int = 0
    total_cost_usd: float = 0
    total_cost_cny: float = 0
    tool_calls: int = 0
    artifacts: int = 0
    telemetry_events: int = 0
    log_records: int = 0
    generated_at: dt.datetime | None = None
    conversation_workspaces: int = 0
    conversation_linked_workspaces: int = 0
    conversation_issues: int = 0
    conversation_issues_with_mr: int = 0
    conversation_issues_delivered: int = 0
    conversation_tokens: int = 0
    conversation_cost_usd: float = 0
    conversation_cost_cny: float = 0
    conversation_cost_unknown_workspaces: int = 0
    cost_currency: str = ""
    usd_to_cny: float = 0
    cost_pricing_version: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cache_hit_rate: float = 0
    success_rate: float = 0
    cancel_rate: float = 0
    execution_average_duration_ms: int = 0
    execution_p50_duration_ms: int = 0
    execution_p95_duration_ms: int = 0
    execution_p99_duration_ms: int = 0
    wait_average_duration_ms: int = 0
    cost_coverage_pct: float = 0
    cost_reported_usd: float = 0
    cost_reported_cny: float = 0
    cost_unknown_runs: int = 0
    unique_issues: int = 0
    runs_per_issue: float = 0
    failures_per_issue: float = 0
    in_progress_issues: int = 0
    issue_p50_execution_duration_ms: int = 0
    issue_p95_execution_duration_ms: int = 0
    weekly_delivered_issues: int = 0
    weekly_active_contributors: int = 0
    weekly_throughput_per_user: float = 0
    merged_mrs: int = 0
    merged_mrs_missing_time: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['externalRuns'] = self.external_runs
        out['qualityRuns'] = self.quality_runs
        out['totalRuns'] = self.total_runs
        out['activeRuns'] = self.active_runs
        out['waitingRuns'] = self.waiting_runs
        out['succeededRuns'] = self.succeeded_runs
        out['failedRuns'] = self.failed_runs
        out['cancelledRuns'] = self.cancelled_runs
        out['reworkedRuns'] = self.reworked_runs
        out['totalReworks'] = self.total_reworks
        out['completionRate'] = self.completion_rate
        out['firstPassRate'] = self.first_pass_rate
        out['averageDurationMs'] = self.average_duration_ms
        out['p50DurationMs'] = self.p50_duration_ms
        out['p95DurationMs'] = self.p95_duration_ms
        out['p99DurationMs'] = self.p99_duration_ms
        out['totalTokens'] = self.total_tokens
        out['totalCostUsd'] = self.total_cost_usd
        out['totalCostCny'] = self.total_cost_cny
        out['toolCalls'] = self.tool_calls
        out['artifacts'] = self.artifacts
        out['telemetryEvents'] = self.telemetry_events
        out['logRecords'] = self.log_records
        out['generatedAt'] = _wire_time(self.generated_at)
        out['conversationWorkspaces'] = self.conversation_workspaces
        out['conversationLinkedWorkspaces'] = self.conversation_linked_workspaces
        out['conversationIssues'] = self.conversation_issues
        out['conversationIssuesWithMr'] = self.conversation_issues_with_mr
        out['conversationIssuesDelivered'] = self.conversation_issues_delivered
        out['conversationTokens'] = self.conversation_tokens
        out['conversationCostUsd'] = self.conversation_cost_usd
        out['conversationCostCny'] = self.conversation_cost_cny
        out['conversationCostUnknownWorkspaces'] = self.conversation_cost_unknown_workspaces
        out['costCurrency'] = self.cost_currency
        out['usdToCny'] = self.usd_to_cny
        out['costPricingVersion'] = self.cost_pricing_version
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        if self.reasoning_tokens != 0: out['reasoningTokens'] = self.reasoning_tokens
        out['cacheHitRate'] = self.cache_hit_rate
        out['successRate'] = self.success_rate
        out['cancelRate'] = self.cancel_rate
        out['executionAverageDurationMs'] = self.execution_average_duration_ms
        out['executionP50DurationMs'] = self.execution_p50_duration_ms
        out['executionP95DurationMs'] = self.execution_p95_duration_ms
        out['executionP99DurationMs'] = self.execution_p99_duration_ms
        out['waitAverageDurationMs'] = self.wait_average_duration_ms
        out['costCoveragePct'] = self.cost_coverage_pct
        out['costReportedUsd'] = self.cost_reported_usd
        out['costReportedCny'] = self.cost_reported_cny
        out['costUnknownRuns'] = self.cost_unknown_runs
        out['uniqueIssues'] = self.unique_issues
        out['runsPerIssue'] = self.runs_per_issue
        out['failuresPerIssue'] = self.failures_per_issue
        out['inProgressIssues'] = self.in_progress_issues
        out['issueP50ExecutionDurationMs'] = self.issue_p50_execution_duration_ms
        out['issueP95ExecutionDurationMs'] = self.issue_p95_execution_duration_ms
        out['weeklyDeliveredIssues'] = self.weekly_delivered_issues
        out['weeklyActiveContributors'] = self.weekly_active_contributors
        out['weeklyThroughputPerUser'] = self.weekly_throughput_per_user
        out['mergedMrs'] = self.merged_mrs
        out['mergedMrsMissingTime'] = self.merged_mrs_missing_time
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsSummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsSummary")
        obj = cls(
            external_runs=_dec_int(_get(data, 'externalRuns')),
            quality_runs=_dec_int(_get(data, 'qualityRuns')),
            total_runs=_dec_int(_get(data, 'totalRuns')),
            active_runs=_dec_int(_get(data, 'activeRuns')),
            waiting_runs=_dec_int(_get(data, 'waitingRuns')),
            succeeded_runs=_dec_int(_get(data, 'succeededRuns')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            cancelled_runs=_dec_int(_get(data, 'cancelledRuns')),
            reworked_runs=_dec_int(_get(data, 'reworkedRuns')),
            total_reworks=_dec_int(_get(data, 'totalReworks')),
            completion_rate=_dec_float(_get(data, 'completionRate')),
            first_pass_rate=_dec_float(_get(data, 'firstPassRate')),
            average_duration_ms=_dec_int(_get(data, 'averageDurationMs')),
            p50_duration_ms=_dec_int(_get(data, 'p50DurationMs')),
            p95_duration_ms=_dec_int(_get(data, 'p95DurationMs')),
            p99_duration_ms=_dec_int(_get(data, 'p99DurationMs')),
            total_tokens=_dec_int(_get(data, 'totalTokens')),
            total_cost_usd=_dec_float(_get(data, 'totalCostUsd')),
            total_cost_cny=_dec_float(_get(data, 'totalCostCny')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            artifacts=_dec_int(_get(data, 'artifacts')),
            telemetry_events=_dec_int(_get(data, 'telemetryEvents')),
            log_records=_dec_int(_get(data, 'logRecords')),
            generated_at=_parse_time(_get(data, 'generatedAt')),
            conversation_workspaces=_dec_int(_get(data, 'conversationWorkspaces')),
            conversation_linked_workspaces=_dec_int(_get(data, 'conversationLinkedWorkspaces')),
            conversation_issues=_dec_int(_get(data, 'conversationIssues')),
            conversation_issues_with_mr=_dec_int(_get(data, 'conversationIssuesWithMr')),
            conversation_issues_delivered=_dec_int(_get(data, 'conversationIssuesDelivered')),
            conversation_tokens=_dec_int(_get(data, 'conversationTokens')),
            conversation_cost_usd=_dec_float(_get(data, 'conversationCostUsd')),
            conversation_cost_cny=_dec_float(_get(data, 'conversationCostCny')),
            conversation_cost_unknown_workspaces=_dec_int(_get(data, 'conversationCostUnknownWorkspaces')),
            cost_currency=_dec_string(_get(data, 'costCurrency')),
            usd_to_cny=_dec_float(_get(data, 'usdToCny')),
            cost_pricing_version=_dec_string(_get(data, 'costPricingVersion')),
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            reasoning_tokens=_dec_int(_get(data, 'reasoningTokens')),
            cache_hit_rate=_dec_float(_get(data, 'cacheHitRate')),
            success_rate=_dec_float(_get(data, 'successRate')),
            cancel_rate=_dec_float(_get(data, 'cancelRate')),
            execution_average_duration_ms=_dec_int(_get(data, 'executionAverageDurationMs')),
            execution_p50_duration_ms=_dec_int(_get(data, 'executionP50DurationMs')),
            execution_p95_duration_ms=_dec_int(_get(data, 'executionP95DurationMs')),
            execution_p99_duration_ms=_dec_int(_get(data, 'executionP99DurationMs')),
            wait_average_duration_ms=_dec_int(_get(data, 'waitAverageDurationMs')),
            cost_coverage_pct=_dec_float(_get(data, 'costCoveragePct')),
            cost_reported_usd=_dec_float(_get(data, 'costReportedUsd')),
            cost_reported_cny=_dec_float(_get(data, 'costReportedCny')),
            cost_unknown_runs=_dec_int(_get(data, 'costUnknownRuns')),
            unique_issues=_dec_int(_get(data, 'uniqueIssues')),
            runs_per_issue=_dec_float(_get(data, 'runsPerIssue')),
            failures_per_issue=_dec_float(_get(data, 'failuresPerIssue')),
            in_progress_issues=_dec_int(_get(data, 'inProgressIssues')),
            issue_p50_execution_duration_ms=_dec_int(_get(data, 'issueP50ExecutionDurationMs')),
            issue_p95_execution_duration_ms=_dec_int(_get(data, 'issueP95ExecutionDurationMs')),
            weekly_delivered_issues=_dec_int(_get(data, 'weeklyDeliveredIssues')),
            weekly_active_contributors=_dec_int(_get(data, 'weeklyActiveContributors')),
            weekly_throughput_per_user=_dec_float(_get(data, 'weeklyThroughputPerUser')),
            merged_mrs=_dec_int(_get(data, 'mergedMrs')),
            merged_mrs_missing_time=_dec_int(_get(data, 'mergedMrsMissingTime')),
        )
        return obj


@dataclass
class AnalyticsSnapshot:
    dashboard: AnalyticsDashboard | None = None
    activity: AnalyticsActivity = field(default_factory=AnalyticsActivity)
    activity_trend: list[AnalyticsActivityPoint] = field(default_factory=list)
    data_errors: list[str] = field(default_factory=list)
    filter: AnalyticsFilter = field(default_factory=AnalyticsFilter)
    summary: AnalyticsSummary = field(default_factory=AnalyticsSummary)
    trend: list[AnalyticsTrendPoint] = field(default_factory=list)
    workflows: list[AnalyticsBreakdown] = field(default_factory=list)
    agents: list[AnalyticsBreakdown] = field(default_factory=list)
    executors: list[AnalyticsBreakdown] = field(default_factory=list)
    models: list[AnalyticsBreakdown] = field(default_factory=list)
    nodes: list[AnalyticsBreakdown] = field(default_factory=list)
    failures: list[AnalyticsFailure] = field(default_factory=list)
    coverage: AnalyticsCoverage = field(default_factory=AnalyticsCoverage)
    deliveries: list[AnalyticsDelivery] = field(default_factory=list)
    delivery: AnalyticsDeliverySummary = field(default_factory=AnalyticsDeliverySummary)
    mr_merges: list[AnalyticsMRMerge] = field(default_factory=list)
    token_usage: list[AnalyticsTokenUsagePoint] = field(default_factory=list)
    issue_sources: list[AnalyticsBreakdown] = field(default_factory=list)
    categories: list[AnalyticsBreakdown] = field(default_factory=list)
    workflow_versions: list[AnalyticsWorkflowVersion] = field(default_factory=list)
    user_usage: list[AnalyticsUserUsage] = field(default_factory=list)
    project_usage: list[AnalyticsProjectUsage] = field(default_factory=list)
    demo: AnalyticsDemoSummary = field(default_factory=AnalyticsDemoSummary)
    run_traces: list[AnalyticsRunTrace] = field(default_factory=list)
    week_hour: list[AnalyticsWeekHourCell] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.dashboard is not None: out['dashboard'] = (self.dashboard.to_wire() if self.dashboard is not None else None)
        out['activity'] = _wire_struct(self.activity)
        out['activityTrend'] = _wire_struct_list(self.activity_trend)
        if self.data_errors: out['dataErrors'] = list(self.data_errors)
        out['filter'] = _wire_struct(self.filter)
        out['summary'] = _wire_struct(self.summary)
        out['trend'] = _wire_struct_list(self.trend)
        out['workflows'] = _wire_struct_list(self.workflows)
        out['agents'] = _wire_struct_list(self.agents)
        out['executors'] = _wire_struct_list(self.executors)
        out['models'] = _wire_struct_list(self.models)
        out['nodes'] = _wire_struct_list(self.nodes)
        out['failures'] = _wire_struct_list(self.failures)
        out['coverage'] = _wire_struct(self.coverage)
        if self.deliveries: out['deliveries'] = _wire_struct_list(self.deliveries)
        out['delivery'] = _wire_struct(self.delivery)
        out['mrMerges'] = _wire_struct_list(self.mr_merges)
        if self.token_usage: out['tokenUsage'] = _wire_struct_list(self.token_usage)
        if self.issue_sources: out['issueSources'] = _wire_struct_list(self.issue_sources)
        if self.categories: out['categories'] = _wire_struct_list(self.categories)
        if self.workflow_versions: out['workflowVersions'] = _wire_struct_list(self.workflow_versions)
        if self.user_usage: out['userUsage'] = _wire_struct_list(self.user_usage)
        if self.project_usage: out['projectUsage'] = _wire_struct_list(self.project_usage)
        out['demo'] = _wire_struct(self.demo)
        if self.run_traces: out['runTraces'] = _wire_struct_list(self.run_traces)
        if self.week_hour: out['weekHour'] = _wire_struct_list(self.week_hour)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsSnapshot:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsSnapshot")
        obj = cls(
            dashboard=_dec_opt_struct(AnalyticsDashboard, _get(data, 'dashboard')),
            activity=_dec_struct(AnalyticsActivity, _get(data, 'activity')),
            activity_trend=[_dec_struct(AnalyticsActivityPoint, x) for x in _dec_list(_get(data, 'activityTrend'))],
            data_errors=_dec_str_list(_get(data, 'dataErrors')),
            filter=_dec_struct(AnalyticsFilter, _get(data, 'filter')),
            summary=_dec_struct(AnalyticsSummary, _get(data, 'summary')),
            trend=[_dec_struct(AnalyticsTrendPoint, x) for x in _dec_list(_get(data, 'trend'))],
            workflows=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'workflows'))],
            agents=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'agents'))],
            executors=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'executors'))],
            models=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'models'))],
            nodes=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'nodes'))],
            failures=[_dec_struct(AnalyticsFailure, x) for x in _dec_list(_get(data, 'failures'))],
            coverage=_dec_struct(AnalyticsCoverage, _get(data, 'coverage')),
            deliveries=[_dec_struct(AnalyticsDelivery, x) for x in _dec_list(_get(data, 'deliveries'))],
            delivery=_dec_struct(AnalyticsDeliverySummary, _get(data, 'delivery')),
            mr_merges=[_dec_struct(AnalyticsMRMerge, x) for x in _dec_list(_get(data, 'mrMerges'))],
            token_usage=[_dec_struct(AnalyticsTokenUsagePoint, x) for x in _dec_list(_get(data, 'tokenUsage'))],
            issue_sources=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'issueSources'))],
            categories=[_dec_struct(AnalyticsBreakdown, x) for x in _dec_list(_get(data, 'categories'))],
            workflow_versions=[_dec_struct(AnalyticsWorkflowVersion, x) for x in _dec_list(_get(data, 'workflowVersions'))],
            user_usage=[_dec_struct(AnalyticsUserUsage, x) for x in _dec_list(_get(data, 'userUsage'))],
            project_usage=[_dec_struct(AnalyticsProjectUsage, x) for x in _dec_list(_get(data, 'projectUsage'))],
            demo=_dec_struct(AnalyticsDemoSummary, _get(data, 'demo')),
            run_traces=[_dec_struct(AnalyticsRunTrace, x) for x in _dec_list(_get(data, 'runTraces'))],
            week_hour=[_dec_struct(AnalyticsWeekHourCell, x) for x in _dec_list(_get(data, 'weekHour'))],
        )
        return obj


@dataclass
class AnalyticsTokenUsagePoint:
    date: str = ""
    user_id: str = ""
    model: str = ""
    tokens: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['date'] = self.date
        out['userId'] = self.user_id
        out['model'] = self.model
        out['tokens'] = self.tokens
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsTokenUsagePoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsTokenUsagePoint")
        obj = cls(
            date=_dec_string(_get(data, 'date')),
            user_id=_dec_string(_get(data, 'userId')),
            model=_dec_string(_get(data, 'model')),
            tokens=_dec_int(_get(data, 'tokens')),
        )
        return obj


@dataclass
class AnalyticsTrendPoint:
    cost_unknown_runs: int = 0
    date: str = ""
    runs: int = 0
    succeeded: int = 0
    failed: int = 0
    reworks: int = 0
    duration_ms: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    execution_duration_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    issues: int = 0
    merged_mrs: int = 0
    conversation_workspaces: int = 0
    conversation_issues: int = 0
    conversation_tokens: int = 0
    conversation_cost_usd: float = 0
    conversation_cost_cny: float = 0
    conversation_cost_unknown_workspaces: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['costUnknownRuns'] = self.cost_unknown_runs
        out['date'] = self.date
        out['runs'] = self.runs
        out['succeeded'] = self.succeeded
        out['failed'] = self.failed
        out['reworks'] = self.reworks
        out['durationMs'] = self.duration_ms
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['executionDurationMs'] = self.execution_duration_ms
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        if self.issues != 0: out['issues'] = self.issues
        out['mergedMrs'] = self.merged_mrs
        if self.conversation_workspaces != 0: out['conversationWorkspaces'] = self.conversation_workspaces
        if self.conversation_issues != 0: out['conversationIssues'] = self.conversation_issues
        if self.conversation_tokens != 0: out['conversationTokens'] = self.conversation_tokens
        if self.conversation_cost_usd != 0: out['conversationCostUsd'] = self.conversation_cost_usd
        if self.conversation_cost_cny != 0: out['conversationCostCny'] = self.conversation_cost_cny
        if self.conversation_cost_unknown_workspaces != 0: out['conversationCostUnknownWorkspaces'] = self.conversation_cost_unknown_workspaces
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsTrendPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsTrendPoint")
        obj = cls(
            cost_unknown_runs=_dec_int(_get(data, 'costUnknownRuns')),
            date=_dec_string(_get(data, 'date')),
            runs=_dec_int(_get(data, 'runs')),
            succeeded=_dec_int(_get(data, 'succeeded')),
            failed=_dec_int(_get(data, 'failed')),
            reworks=_dec_int(_get(data, 'reworks')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            execution_duration_ms=_dec_int(_get(data, 'executionDurationMs')),
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            issues=_dec_int(_get(data, 'issues')),
            merged_mrs=_dec_int(_get(data, 'mergedMrs')),
            conversation_workspaces=_dec_int(_get(data, 'conversationWorkspaces')),
            conversation_issues=_dec_int(_get(data, 'conversationIssues')),
            conversation_tokens=_dec_int(_get(data, 'conversationTokens')),
            conversation_cost_usd=_dec_float(_get(data, 'conversationCostUsd')),
            conversation_cost_cny=_dec_float(_get(data, 'conversationCostCny')),
            conversation_cost_unknown_workspaces=_dec_int(_get(data, 'conversationCostUnknownWorkspaces')),
        )
        return obj


@dataclass
class AnalyticsUserUsage:
    user_id: str = ""
    date: str = ""
    runs: int = 0
    success: int = 0
    failed: int = 0
    tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    cost_known: bool = False
    duration_ms: int = 0
    execution_duration_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['userId'] = self.user_id
        out['date'] = self.date
        out['runs'] = self.runs
        out['success'] = self.success
        out['failed'] = self.failed
        out['tokens'] = self.tokens
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['costKnown'] = self.cost_known
        out['durationMs'] = self.duration_ms
        out['executionDurationMs'] = self.execution_duration_ms
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsUserUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsUserUsage")
        obj = cls(
            user_id=_dec_string(_get(data, 'userId')),
            date=_dec_string(_get(data, 'date')),
            runs=_dec_int(_get(data, 'runs')),
            success=_dec_int(_get(data, 'success')),
            failed=_dec_int(_get(data, 'failed')),
            tokens=_dec_int(_get(data, 'tokens')),
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            execution_duration_ms=_dec_int(_get(data, 'executionDurationMs')),
        )
        return obj


@dataclass
class AnalyticsWeekHourCell:
    weekday: int = 0
    hour: int = 0
    runs: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['weekday'] = self.weekday
        out['hour'] = self.hour
        out['runs'] = self.runs
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsWeekHourCell:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsWeekHourCell")
        obj = cls(
            weekday=_dec_int(_get(data, 'weekday')),
            hour=_dec_int(_get(data, 'hour')),
            runs=_dec_int(_get(data, 'runs')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
        )
        return obj


@dataclass
class AnalyticsWorkflowVersion:
    cost_unknown_runs: int = 0
    workflow_id: str = ""
    name: str = ""
    version: int = 0
    runs: int = 0
    succeeded: int = 0
    failed: int = 0
    insufficient_sample: bool = False
    success_rate: float = 0
    average_duration_ms: int = 0
    average_execution_duration_ms: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['costUnknownRuns'] = self.cost_unknown_runs
        out['workflowId'] = self.workflow_id
        out['name'] = self.name
        out['version'] = self.version
        out['runs'] = self.runs
        out['succeeded'] = self.succeeded
        out['failed'] = self.failed
        out['insufficientSample'] = self.insufficient_sample
        out['successRate'] = self.success_rate
        out['averageDurationMs'] = self.average_duration_ms
        out['averageExecutionDurationMs'] = self.average_execution_duration_ms
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AnalyticsWorkflowVersion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AnalyticsWorkflowVersion")
        obj = cls(
            cost_unknown_runs=_dec_int(_get(data, 'costUnknownRuns')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            name=_dec_string(_get(data, 'name')),
            version=_dec_int(_get(data, 'version')),
            runs=_dec_int(_get(data, 'runs')),
            succeeded=_dec_int(_get(data, 'succeeded')),
            failed=_dec_int(_get(data, 'failed')),
            insufficient_sample=_dec_bool(_get(data, 'insufficientSample')),
            success_rate=_dec_float(_get(data, 'successRate')),
            average_duration_ms=_dec_int(_get(data, 'averageDurationMs')),
            average_execution_duration_ms=_dec_int(_get(data, 'averageExecutionDurationMs')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
        )
        return obj


@dataclass
class ApprovalReviewAPIConfig:
    protocol: str = ""
    base_url: str = ""
    model: str = ""
    api_key: str = ""
    api_key_configured: bool = False
    api_key_clear: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.protocol != "": out['protocol'] = self.protocol
        if self.base_url != "": out['baseUrl'] = self.base_url
        if self.model != "": out['model'] = self.model
        if self.api_key != "": out['apiKey'] = self.api_key
        if self.api_key_configured: out['apiKeyConfigured'] = self.api_key_configured
        if self.api_key_clear: out['apiKeyClear'] = self.api_key_clear
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ApprovalReviewAPIConfig:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ApprovalReviewAPIConfig")
        obj = cls(
            protocol=_dec_string(_get(data, 'protocol')),
            base_url=_dec_string(_get(data, 'baseUrl')),
            model=_dec_string(_get(data, 'model')),
            api_key=_dec_string(_get(data, 'apiKey')),
            api_key_configured=_dec_bool(_get(data, 'apiKeyConfigured')),
            api_key_clear=_dec_bool(_get(data, 'apiKeyClear')),
        )
        return obj


@dataclass
class Artifact:
    id: str = ""
    run_id: str = ""
    node_id: str = ""
    attempt: int = 0
    name: str = ""
    path: str = ""
    media_type: str = ""
    size: int = 0
    sha256: str = ""
    content: str = ""
    blob_id: str = ""
    stale: bool = False
    repository_dir: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['runId'] = self.run_id
        out['nodeId'] = self.node_id
        out['attempt'] = self.attempt
        out['name'] = self.name
        out['path'] = self.path
        out['mediaType'] = self.media_type
        out['size'] = self.size
        out['sha256'] = self.sha256
        out['content'] = self.content
        if self.stale: out['stale'] = self.stale
        if self.repository_dir != "": out['repositoryDir'] = self.repository_dir
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Artifact:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Artifact")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            attempt=_dec_int(_get(data, 'attempt')),
            name=_dec_string(_get(data, 'name')),
            path=_dec_string(_get(data, 'path')),
            media_type=_dec_string(_get(data, 'mediaType')),
            size=_dec_int(_get(data, 'size')),
            sha256=_dec_string(_get(data, 'sha256')),
            content=_dec_string(_get(data, 'content')),
            stale=_dec_bool(_get(data, 'stale')),
            repository_dir=_dec_string(_get(data, 'repositoryDir')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class ArtifactBlob:
    id: str = ""
    size: int = 0
    sha256: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['size'] = self.size
        out['sha256'] = self.sha256
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ArtifactBlob:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ArtifactBlob")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            size=_dec_int(_get(data, 'size')),
            sha256=_dec_string(_get(data, 'sha256')),
        )
        return obj


@dataclass
class ArtifactContract:
    name: str = ""
    path: str = ""
    media_type: str = ""
    required: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['path'] = self.path
        if self.media_type != "": out['mediaType'] = self.media_type
        out['required'] = self.required
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ArtifactContract:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ArtifactContract")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            path=_dec_string(_get(data, 'path')),
            media_type=_dec_string(_get(data, 'mediaType')),
            required=_dec_bool(_get(data, 'required')),
        )
        return obj


@dataclass
class ArtifactRef:
    id: str = ""
    version: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['version'] = self.version
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ArtifactRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ArtifactRef")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            version=_dec_int(_get(data, 'version')),
        )
        return obj


@dataclass
class AssetVersion:
    asset_kind: str = ""
    asset_id: str = ""
    version: int = 0
    content: str = ""
    hash: str = ""
    source: str = ""
    proposal_id: str = ""
    note: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None
    current: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        out['version'] = self.version
        out['content'] = self.content
        out['hash'] = self.hash
        out['source'] = self.source
        if self.proposal_id != "": out['proposalId'] = self.proposal_id
        if self.note != "": out['note'] = self.note
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        if self.current: out['current'] = self.current
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssetVersion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssetVersion")
        obj = cls(
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            version=_dec_int(_get(data, 'version')),
            content=_dec_string(_get(data, 'content')),
            hash=_dec_string(_get(data, 'hash')),
            source=_dec_string(_get(data, 'source')),
            proposal_id=_dec_string(_get(data, 'proposalId')),
            note=_dec_string(_get(data, 'note')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            current=_dec_bool(_get(data, 'current')),
        )
        return obj


@dataclass
class AssistantActivityEvent:
    kind: str = ""
    text: str = ""
    tool: str = ""
    detail: str = ""
    id: str = ""
    failed: bool = False
    full: bool = False
    at: dt.datetime | None = None
    parent: str = ""
    subagent: str = ""
    role: str = ""
    agent_id: str = ""
    outcome: str = ""
    model: str = ""
    input: str = ""
    output: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['kind'] = self.kind
        if self.text != "": out['text'] = self.text
        if self.tool != "": out['tool'] = self.tool
        if self.detail != "": out['detail'] = self.detail
        if self.id != "": out['id'] = self.id
        if self.failed: out['failed'] = self.failed
        if self.full: out['full'] = self.full
        if self.at is not None: out['at'] = _wire_time_opt(self.at)
        if self.parent != "": out['parent'] = self.parent
        if self.subagent != "": out['subagent'] = self.subagent
        if self.role != "": out['role'] = self.role
        if self.agent_id != "": out['agentId'] = self.agent_id
        if self.outcome != "": out['outcome'] = self.outcome
        if self.model != "": out['model'] = self.model
        if self.input != "": out['input'] = self.input
        if self.output != "": out['output'] = self.output
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantActivityEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantActivityEvent")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            text=_dec_string(_get(data, 'text')),
            tool=_dec_string(_get(data, 'tool')),
            detail=_dec_string(_get(data, 'detail')),
            id=_dec_string(_get(data, 'id')),
            failed=_dec_bool(_get(data, 'failed')),
            full=_dec_bool(_get(data, 'full')),
            at=_parse_time(_get(data, 'at')),
            parent=_dec_string(_get(data, 'parent')),
            subagent=_dec_string(_get(data, 'subagent')),
            role=_dec_string(_get(data, 'role')),
            agent_id=_dec_string(_get(data, 'agentId')),
            outcome=_dec_string(_get(data, 'outcome')),
            model=_dec_string(_get(data, 'model')),
            input=_dec_string(_get(data, 'input')),
            output=_dec_string(_get(data, 'output')),
        )
        return obj


@dataclass
class AssistantActivityPage:
    events: list[AssistantActivityEvent] = field(default_factory=list)
    next: int | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['events'] = _wire_struct_list(self.events)
        if self.next is not None: out['next'] = self.next
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantActivityPage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantActivityPage")
        obj = cls(
            events=[_dec_struct(AssistantActivityEvent, x) for x in _dec_list(_get(data, 'events'))],
            next=_dec_opt_int(_get(data, 'next')),
        )
        return obj


@dataclass
class AssistantAssetRef:
    kind: str = ""
    id: str = ""
    name: str = ""
    project_id: str = ""
    status: str = ""
    tool: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['kind'] = self.kind
        out['id'] = self.id
        if self.name != "": out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.status != "": out['status'] = self.status
        if self.tool != "": out['tool'] = self.tool
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantAssetRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantAssetRef")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            status=_dec_string(_get(data, 'status')),
            tool=_dec_string(_get(data, 'tool')),
        )
        return obj


@dataclass
class AssistantAttachment:
    id: str = ""
    name: str = ""
    mime_type: str = ""
    size: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['mimeType'] = self.mime_type
        out['size'] = self.size
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantAttachment:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantAttachment")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            mime_type=_dec_string(_get(data, 'mimeType')),
            size=_dec_int(_get(data, 'size')),
        )
        return obj


@dataclass
class AssistantCLIAttempt:
    id: str = ""
    engine: str = ""
    model: str = ""
    resume: bool = False
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    phase: str = ""
    status: str = ""
    exit_code: int | None = None
    error: str = ""
    stderr: list[str] = field(default_factory=list)
    events: list[AssistantDiagnosticEvent] = field(default_factory=list)
    cli_version: str = ""
    version_source: str = ""
    binary_source: str = ""
    endpoint: str = ""
    protocol: str = ""
    effort: str = ""
    process: AssistantDiagnosticProcess | None = None
    first_stderr: list[str] = field(default_factory=list)
    first_error: AssistantDiagnosticEvent | None = None
    native_session_id: str = ""
    native_turn_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['engine'] = self.engine
        if self.model != "": out['model'] = self.model
        out['resume'] = self.resume
        out['startedAt'] = _wire_time(self.started_at)
        if self.finished_at is not None: out['finishedAt'] = _wire_time_opt(self.finished_at)
        out['phase'] = self.phase
        out['status'] = self.status
        if self.exit_code is not None: out['exitCode'] = self.exit_code
        if self.error != "": out['error'] = self.error
        if self.stderr: out['stderr'] = list(self.stderr)
        if self.events: out['events'] = _wire_struct_list(self.events)
        if self.cli_version != "": out['cliVersion'] = self.cli_version
        if self.version_source != "": out['versionSource'] = self.version_source
        if self.binary_source != "": out['binarySource'] = self.binary_source
        if self.endpoint != "": out['endpoint'] = self.endpoint
        if self.protocol != "": out['protocol'] = self.protocol
        if self.effort != "": out['effort'] = self.effort
        if self.process is not None: out['process'] = (self.process.to_wire() if self.process is not None else None)
        if self.first_stderr: out['firstStderr'] = list(self.first_stderr)
        if self.first_error is not None: out['firstError'] = (self.first_error.to_wire() if self.first_error is not None else None)
        if self.native_session_id != "": out['nativeSessionId'] = self.native_session_id
        if self.native_turn_id != "": out['nativeTurnId'] = self.native_turn_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantCLIAttempt:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantCLIAttempt")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            engine=_dec_string(_get(data, 'engine')),
            model=_dec_string(_get(data, 'model')),
            resume=_dec_bool(_get(data, 'resume')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            phase=_dec_string(_get(data, 'phase')),
            status=_dec_string(_get(data, 'status')),
            exit_code=_dec_opt_int(_get(data, 'exitCode')),
            error=_dec_string(_get(data, 'error')),
            stderr=_dec_str_list(_get(data, 'stderr')),
            events=[_dec_struct(AssistantDiagnosticEvent, x) for x in _dec_list(_get(data, 'events'))],
            cli_version=_dec_string(_get(data, 'cliVersion')),
            version_source=_dec_string(_get(data, 'versionSource')),
            binary_source=_dec_string(_get(data, 'binarySource')),
            endpoint=_dec_string(_get(data, 'endpoint')),
            protocol=_dec_string(_get(data, 'protocol')),
            effort=_dec_string(_get(data, 'effort')),
            process=_dec_opt_struct(AssistantDiagnosticProcess, _get(data, 'process')),
            first_stderr=_dec_str_list(_get(data, 'firstStderr')),
            first_error=_dec_opt_struct(AssistantDiagnosticEvent, _get(data, 'firstError')),
            native_session_id=_dec_string(_get(data, 'nativeSessionId')),
            native_turn_id=_dec_string(_get(data, 'nativeTurnId')),
        )
        return obj


@dataclass
class AssistantDefaults:
    executor: str = ""
    model: str = ""
    effort: str = ""
    approval: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.executor != "": out['executor'] = self.executor
        if self.model != "": out['model'] = self.model
        if self.effort != "": out['effort'] = self.effort
        if self.approval != "": out['approval'] = self.approval
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDefaults:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDefaults")
        obj = cls(
            executor=_dec_string(_get(data, 'executor')),
            model=_dec_string(_get(data, 'model')),
            effort=_dec_string(_get(data, 'effort')),
            approval=_dec_string(_get(data, 'approval')),
        )
        return obj


@dataclass
class AssistantDiagnosticAssessment:
    outcome: str = ""
    summary: str = ""
    evidence: list[str] = field(default_factory=list)
    unknowns: list[str] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['outcome'] = self.outcome
        out['summary'] = self.summary
        if self.evidence: out['evidence'] = list(self.evidence)
        if self.unknowns: out['unknowns'] = list(self.unknowns)
        if self.next_steps: out['nextSteps'] = list(self.next_steps)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnosticAssessment:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnosticAssessment")
        obj = cls(
            outcome=_dec_string(_get(data, 'outcome')),
            summary=_dec_string(_get(data, 'summary')),
            evidence=_dec_str_list(_get(data, 'evidence')),
            unknowns=_dec_str_list(_get(data, 'unknowns')),
            next_steps=_dec_str_list(_get(data, 'nextSteps')),
        )
        return obj


@dataclass
class AssistantDiagnosticEnvironment:
    platform_version: str = ""
    revision: str = ""
    modified: bool | None = None
    go_version: str = ""
    os: str = ""
    arch: str = ""
    instance_id: str = ""
    instance_started_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['platformVersion'] = self.platform_version
        if self.revision != "": out['revision'] = self.revision
        if self.modified is not None: out['modified'] = self.modified
        out['goVersion'] = self.go_version
        out['os'] = self.os
        out['arch'] = self.arch
        out['instanceId'] = self.instance_id
        out['instanceStartedAt'] = _wire_time(self.instance_started_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnosticEnvironment:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnosticEnvironment")
        obj = cls(
            platform_version=_dec_string(_get(data, 'platformVersion')),
            revision=_dec_string(_get(data, 'revision')),
            modified=_dec_opt_bool(_get(data, 'modified')),
            go_version=_dec_string(_get(data, 'goVersion')),
            os=_dec_string(_get(data, 'os')),
            arch=_dec_string(_get(data, 'arch')),
            instance_id=_dec_string(_get(data, 'instanceId')),
            instance_started_at=_parse_time(_get(data, 'instanceStartedAt')),
        )
        return obj


@dataclass
class AssistantDiagnosticEvent:
    at: dt.datetime | None = None
    kind: str = ""
    message: str = ""
    code: str = ""
    phase: str = ""
    request_id: str = ""
    trace_id: str = ""
    status_code: int = 0
    retryable: bool | None = None
    sequence: int = 0
    source: str = ""
    attempt_id: str = ""
    tool_id: str = ""
    tool: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['at'] = _wire_time(self.at)
        out['kind'] = self.kind
        if self.message != "": out['message'] = self.message
        if self.code != "": out['code'] = self.code
        if self.phase != "": out['phase'] = self.phase
        if self.request_id != "": out['requestId'] = self.request_id
        if self.trace_id != "": out['traceId'] = self.trace_id
        if self.status_code != 0: out['statusCode'] = self.status_code
        if self.retryable is not None: out['retryable'] = self.retryable
        if self.sequence != 0: out['sequence'] = self.sequence
        if self.source != "": out['source'] = self.source
        if self.attempt_id != "": out['attemptId'] = self.attempt_id
        if self.tool_id != "": out['toolId'] = self.tool_id
        if self.tool != "": out['tool'] = self.tool
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnosticEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnosticEvent")
        obj = cls(
            at=_parse_time(_get(data, 'at')),
            kind=_dec_string(_get(data, 'kind')),
            message=_dec_string(_get(data, 'message')),
            code=_dec_string(_get(data, 'code')),
            phase=_dec_string(_get(data, 'phase')),
            request_id=_dec_string(_get(data, 'requestId')),
            trace_id=_dec_string(_get(data, 'traceId')),
            status_code=_dec_int(_get(data, 'statusCode')),
            retryable=_dec_opt_bool(_get(data, 'retryable')),
            sequence=_dec_int(_get(data, 'sequence')),
            source=_dec_string(_get(data, 'source')),
            attempt_id=_dec_string(_get(data, 'attemptId')),
            tool_id=_dec_string(_get(data, 'toolId')),
            tool=_dec_string(_get(data, 'tool')),
        )
        return obj


@dataclass
class AssistantDiagnosticProcess:
    pid: int = 0
    state: str = ""
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    signal: str = ""
    user_cpu_ms: int = 0
    system_cpu_ms: int = 0
    stdout_lines: int = 0
    stderr_lines: int = 0
    first_stdout_at: dt.datetime | None = None
    last_stdout_at: dt.datetime | None = None
    first_stderr_at: dt.datetime | None = None
    last_stderr_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.pid != 0: out['pid'] = self.pid
        out['state'] = self.state
        if self.started_at is not None: out['startedAt'] = _wire_time_opt(self.started_at)
        if self.finished_at is not None: out['finishedAt'] = _wire_time_opt(self.finished_at)
        if self.signal != "": out['signal'] = self.signal
        if self.user_cpu_ms != 0: out['userCpuMs'] = self.user_cpu_ms
        if self.system_cpu_ms != 0: out['systemCpuMs'] = self.system_cpu_ms
        out['stdoutLines'] = self.stdout_lines
        out['stderrLines'] = self.stderr_lines
        if self.first_stdout_at is not None: out['firstStdoutAt'] = _wire_time_opt(self.first_stdout_at)
        if self.last_stdout_at is not None: out['lastStdoutAt'] = _wire_time_opt(self.last_stdout_at)
        if self.first_stderr_at is not None: out['firstStderrAt'] = _wire_time_opt(self.first_stderr_at)
        if self.last_stderr_at is not None: out['lastStderrAt'] = _wire_time_opt(self.last_stderr_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnosticProcess:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnosticProcess")
        obj = cls(
            pid=_dec_int(_get(data, 'pid')),
            state=_dec_string(_get(data, 'state')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            signal=_dec_string(_get(data, 'signal')),
            user_cpu_ms=_dec_int(_get(data, 'userCpuMs')),
            system_cpu_ms=_dec_int(_get(data, 'systemCpuMs')),
            stdout_lines=_dec_int(_get(data, 'stdoutLines')),
            stderr_lines=_dec_int(_get(data, 'stderrLines')),
            first_stdout_at=_parse_time(_get(data, 'firstStdoutAt')),
            last_stdout_at=_parse_time(_get(data, 'lastStdoutAt')),
            first_stderr_at=_parse_time(_get(data, 'firstStderrAt')),
            last_stderr_at=_parse_time(_get(data, 'lastStderrAt')),
        )
        return obj


@dataclass
class AssistantDiagnosticTermination:
    at: dt.datetime | None = None
    code: str = ""
    source: str = ""
    message: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['at'] = _wire_time(self.at)
        out['code'] = self.code
        out['source'] = self.source
        out['message'] = self.message
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnosticTermination:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnosticTermination")
        obj = cls(
            at=_parse_time(_get(data, 'at')),
            code=_dec_string(_get(data, 'code')),
            source=_dec_string(_get(data, 'source')),
            message=_dec_string(_get(data, 'message')),
        )
        return obj


@dataclass
class AssistantDiagnosticTool:
    id: str = ""
    attempt_id: str = ""
    source: str = ""
    name: str = ""
    parent_id: str = ""
    status: str = ""
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    error: str = ""
    exit_code: int | None = None
    status_code: int = 0
    request_id: str = ""
    trace_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.attempt_id != "": out['attemptId'] = self.attempt_id
        out['source'] = self.source
        out['name'] = self.name
        if self.parent_id != "": out['parentId'] = self.parent_id
        out['status'] = self.status
        out['startedAt'] = _wire_time(self.started_at)
        if self.finished_at is not None: out['finishedAt'] = _wire_time_opt(self.finished_at)
        if self.error != "": out['error'] = self.error
        if self.exit_code is not None: out['exitCode'] = self.exit_code
        if self.status_code != 0: out['statusCode'] = self.status_code
        if self.request_id != "": out['requestId'] = self.request_id
        if self.trace_id != "": out['traceId'] = self.trace_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnosticTool:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnosticTool")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            attempt_id=_dec_string(_get(data, 'attemptId')),
            source=_dec_string(_get(data, 'source')),
            name=_dec_string(_get(data, 'name')),
            parent_id=_dec_string(_get(data, 'parentId')),
            status=_dec_string(_get(data, 'status')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            error=_dec_string(_get(data, 'error')),
            exit_code=_dec_opt_int(_get(data, 'exitCode')),
            status_code=_dec_int(_get(data, 'statusCode')),
            request_id=_dec_string(_get(data, 'requestId')),
            trace_id=_dec_string(_get(data, 'traceId')),
        )
        return obj


@dataclass
class AssistantDiagnostics:
    version: int = 0
    generation_id: str = ""
    session_id: str = ""
    status: str = ""
    started_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    failure: AssistantFailure | None = None
    error: str = ""
    attempts: list[AssistantCLIAttempt] = field(default_factory=list)
    truncated: bool = False
    environment: AssistantDiagnosticEnvironment | None = None
    last_checkpoint_at: dt.datetime | None = None
    timeline: list[AssistantDiagnosticEvent] = field(default_factory=list)
    tools: list[AssistantDiagnosticTool] = field(default_factory=list)
    termination: AssistantDiagnosticTermination | None = None
    assessment: AssistantDiagnosticAssessment | None = None
    coverage: list[str] = field(default_factory=list)
    dropped: dict[str, int] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['version'] = self.version
        out['generationId'] = self.generation_id
        out['sessionId'] = self.session_id
        out['status'] = self.status
        out['startedAt'] = _wire_time(self.started_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.failure is not None: out['failure'] = (self.failure.to_wire() if self.failure is not None else None)
        if self.error != "": out['error'] = self.error
        out['attempts'] = _wire_struct_list(self.attempts)
        if self.truncated: out['truncated'] = self.truncated
        if self.environment is not None: out['environment'] = (self.environment.to_wire() if self.environment is not None else None)
        if self.last_checkpoint_at is not None: out['lastCheckpointAt'] = _wire_time_opt(self.last_checkpoint_at)
        if self.timeline: out['timeline'] = _wire_struct_list(self.timeline)
        if self.tools: out['tools'] = _wire_struct_list(self.tools)
        if self.termination is not None: out['termination'] = (self.termination.to_wire() if self.termination is not None else None)
        if self.assessment is not None: out['assessment'] = (self.assessment.to_wire() if self.assessment is not None else None)
        if self.coverage: out['coverage'] = list(self.coverage)
        if self.dropped: out['dropped'] = (dict(self.dropped) if self.dropped is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantDiagnostics:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantDiagnostics")
        obj = cls(
            version=_dec_int(_get(data, 'version')),
            generation_id=_dec_string(_get(data, 'generationId')),
            session_id=_dec_string(_get(data, 'sessionId')),
            status=_dec_string(_get(data, 'status')),
            started_at=_parse_time(_get(data, 'startedAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            failure=_dec_opt_struct(AssistantFailure, _get(data, 'failure')),
            error=_dec_string(_get(data, 'error')),
            attempts=[_dec_struct(AssistantCLIAttempt, x) for x in _dec_list(_get(data, 'attempts'))],
            truncated=_dec_bool(_get(data, 'truncated')),
            environment=_dec_opt_struct(AssistantDiagnosticEnvironment, _get(data, 'environment')),
            last_checkpoint_at=_parse_time(_get(data, 'lastCheckpointAt')),
            timeline=[_dec_struct(AssistantDiagnosticEvent, x) for x in _dec_list(_get(data, 'timeline'))],
            tools=[_dec_struct(AssistantDiagnosticTool, x) for x in _dec_list(_get(data, 'tools'))],
            termination=_dec_opt_struct(AssistantDiagnosticTermination, _get(data, 'termination')),
            assessment=_dec_opt_struct(AssistantDiagnosticAssessment, _get(data, 'assessment')),
            coverage=_dec_str_list(_get(data, 'coverage')),
            dropped=_dec_int_map(_get(data, 'dropped')),
        )
        return obj


@dataclass
class AssistantExecutionTarget:
    pool: str = ""
    runner_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['pool'] = self.pool
        if self.runner_id != "": out['runnerId'] = self.runner_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantExecutionTarget:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantExecutionTarget")
        obj = cls(
            pool=_dec_string(_get(data, 'pool')),
            runner_id=_dec_string(_get(data, 'runnerId')),
        )
        return obj


@dataclass
class AssistantFailure:
    code: str = ""
    phase: str = ""
    message: str = ""
    status_code: int = 0
    suggestion: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['code'] = self.code
        out['phase'] = self.phase
        out['message'] = self.message
        if self.status_code != 0: out['statusCode'] = self.status_code
        if self.suggestion != "": out['suggestion'] = self.suggestion
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantFailure:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantFailure")
        obj = cls(
            code=_dec_string(_get(data, 'code')),
            phase=_dec_string(_get(data, 'phase')),
            message=_dec_string(_get(data, 'message')),
            status_code=_dec_int(_get(data, 'statusCode')),
            suggestion=_dec_string(_get(data, 'suggestion')),
        )
        return obj


@dataclass
class AssistantGeneration:
    started_at: dt.datetime | None = None
    trigger: str = ""
    trigger_id: str = ""
    id: str = ""
    client_request_id: str = ""
    session_id: str = ""
    actor_id: int = 0
    actor_name: str = ""
    user_id: int = 0
    project_id: str = ""
    status: str = ""
    runtime_mode: str = ""
    workspace_run_id: str = ""
    workspace_warning: str = ""
    error: str = ""
    failure: AssistantFailure | None = None
    events: list[AssistantGenerationEvent] = field(default_factory=list)
    stream: AssistantStreamSnapshot | None = None
    reply: Any = None
    steer: AssistantSteer | None = None
    updated_at: dt.datetime | None = None
    cancel_requested: bool = False
    message_count: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['startedAt'] = _wire_time(self.started_at)
        if self.trigger != "": out['trigger'] = self.trigger
        if self.trigger_id != "": out['triggerId'] = self.trigger_id
        out['id'] = self.id
        if self.client_request_id != "": out['clientRequestId'] = self.client_request_id
        out['sessionId'] = self.session_id
        if self.actor_id != 0: out['actorId'] = self.actor_id
        if self.actor_name != "": out['actorName'] = self.actor_name
        out['projectId'] = self.project_id
        out['status'] = self.status
        if self.runtime_mode != "": out['runtimeMode'] = self.runtime_mode
        if self.workspace_run_id != "": out['workspaceRunId'] = self.workspace_run_id
        if self.workspace_warning != "": out['workspaceWarning'] = self.workspace_warning
        if self.error != "": out['error'] = self.error
        if self.failure is not None: out['failure'] = (self.failure.to_wire() if self.failure is not None else None)
        out['events'] = _wire_struct_list(self.events)
        if self.stream is not None: out['stream'] = (self.stream.to_wire() if self.stream is not None else None)
        if _has_raw(self.reply): out['reply'] = _wire_raw(self.reply)
        if self.steer is not None: out['steer'] = (self.steer.to_wire() if self.steer is not None else None)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.cancel_requested: out['cancelRequested'] = self.cancel_requested
        if self.message_count != 0: out['messageCount'] = self.message_count
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantGeneration:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantGeneration")
        obj = cls(
            started_at=_parse_time(_get(data, 'startedAt')),
            trigger=_dec_string(_get(data, 'trigger')),
            trigger_id=_dec_string(_get(data, 'triggerId')),
            id=_dec_string(_get(data, 'id')),
            client_request_id=_dec_string(_get(data, 'clientRequestId')),
            session_id=_dec_string(_get(data, 'sessionId')),
            actor_id=_dec_int(_get(data, 'actorId')),
            actor_name=_dec_string(_get(data, 'actorName')),
            project_id=_dec_string(_get(data, 'projectId')),
            status=_dec_string(_get(data, 'status')),
            runtime_mode=_dec_string(_get(data, 'runtimeMode')),
            workspace_run_id=_dec_string(_get(data, 'workspaceRunId')),
            workspace_warning=_dec_string(_get(data, 'workspaceWarning')),
            error=_dec_string(_get(data, 'error')),
            failure=_dec_opt_struct(AssistantFailure, _get(data, 'failure')),
            events=[_dec_struct(AssistantGenerationEvent, x) for x in _dec_list(_get(data, 'events'))],
            stream=_dec_opt_struct(AssistantStreamSnapshot, _get(data, 'stream')),
            reply=_copy_raw(_get(data, 'reply')),
            steer=_dec_opt_struct(AssistantSteer, _get(data, 'steer')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            cancel_requested=_dec_bool(_get(data, 'cancelRequested')),
            message_count=_dec_int(_get(data, 'messageCount')),
        )
        return obj


@dataclass
class AssistantGenerationEvent:
    sequence: int = 0
    data: Any = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sequence'] = self.sequence
        out['data'] = _wire_raw(self.data)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantGenerationEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantGenerationEvent")
        obj = cls(
            sequence=_dec_int(_get(data, 'sequence')),
            data=_copy_raw(_get(data, 'data')),
        )
        return obj


@dataclass
class AssistantMessage:
    knowledge_reads: list[KnowledgeRead] = field(default_factory=list)
    assets: list[AssistantAssetRef] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)
    activity: list[AssistantActivityEvent] = field(default_factory=list)
    trigger: str = ""
    trigger_id: str = ""
    started_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    author_id: int = 0
    author_name: str = ""
    speaker_name: str = ""
    speaker_agent_id: str = ""
    model: str = ""
    usage: TokenUsage | None = None
    role: str = ""
    content: str = ""
    references: list[AssistantReference] = field(default_factory=list)
    attachments: list[AssistantAttachment] = field(default_factory=list)
    activity_ref: str = ""
    unfinished: str = ""
    generation_id: str = ""
    failure: AssistantFailure | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.knowledge_reads: out['knowledgeReads'] = _wire_struct_list(self.knowledge_reads)
        if self.assets: out['assets'] = _wire_struct_list(self.assets)
        if self.run_ids: out['runIds'] = list(self.run_ids)
        if self.activity: out['activity'] = _wire_struct_list(self.activity)
        if self.trigger != "": out['trigger'] = self.trigger
        if self.trigger_id != "": out['triggerId'] = self.trigger_id
        if self.started_at is not None: out['startedAt'] = _wire_time_opt(self.started_at)
        out['createdAt'] = _wire_time(self.created_at)
        if self.author_id != 0: out['authorId'] = self.author_id
        if self.author_name != "": out['authorName'] = self.author_name
        if self.speaker_name != "": out['speakerName'] = self.speaker_name
        if self.speaker_agent_id != "": out['speakerAgentId'] = self.speaker_agent_id
        if self.model != "": out['model'] = self.model
        if self.usage is not None: out['usage'] = (self.usage.to_wire() if self.usage is not None else None)
        out['role'] = self.role
        out['content'] = self.content
        if self.references: out['references'] = _wire_struct_list(self.references)
        if self.attachments: out['attachments'] = _wire_struct_list(self.attachments)
        if self.activity_ref != "": out['activityRef'] = self.activity_ref
        if self.unfinished != "": out['unfinished'] = self.unfinished
        if self.generation_id != "": out['generationId'] = self.generation_id
        if self.failure is not None: out['failure'] = (self.failure.to_wire() if self.failure is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantMessage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantMessage")
        obj = cls(
            knowledge_reads=[_dec_struct(KnowledgeRead, x) for x in _dec_list(_get(data, 'knowledgeReads'))],
            assets=[_dec_struct(AssistantAssetRef, x) for x in _dec_list(_get(data, 'assets'))],
            run_ids=_dec_str_list(_get(data, 'runIds')),
            activity=[_dec_struct(AssistantActivityEvent, x) for x in _dec_list(_get(data, 'activity'))],
            trigger=_dec_string(_get(data, 'trigger')),
            trigger_id=_dec_string(_get(data, 'triggerId')),
            started_at=_parse_time(_get(data, 'startedAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            author_id=_dec_int(_get(data, 'authorId')),
            author_name=_dec_string(_get(data, 'authorName')),
            speaker_name=_dec_string(_get(data, 'speakerName')),
            speaker_agent_id=_dec_string(_get(data, 'speakerAgentId')),
            model=_dec_string(_get(data, 'model')),
            usage=_dec_opt_struct(TokenUsage, _get(data, 'usage')),
            role=_dec_string(_get(data, 'role')),
            content=_dec_string(_get(data, 'content')),
            references=[_dec_struct(AssistantReference, x) for x in _dec_list(_get(data, 'references'))],
            attachments=[_dec_struct(AssistantAttachment, x) for x in _dec_list(_get(data, 'attachments'))],
            activity_ref=_dec_string(_get(data, 'activityRef')),
            unfinished=_dec_string(_get(data, 'unfinished')),
            generation_id=_dec_string(_get(data, 'generationId')),
            failure=_dec_opt_struct(AssistantFailure, _get(data, 'failure')),
        )
        return obj


@dataclass
class AssistantNativeApproval:
    id: str = ""
    generation_id: str = ""
    actor_id: int = 0
    tool: str = ""
    summary: str = ""
    input: Any = None
    input_digest: str = ""
    decision: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.generation_id != "": out['generationId'] = self.generation_id
        out['actorId'] = self.actor_id
        out['tool'] = self.tool
        if self.summary != "": out['summary'] = self.summary
        out['input'] = _wire_raw(self.input)
        out['decision'] = self.decision
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantNativeApproval:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantNativeApproval")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            generation_id=_dec_string(_get(data, 'generationId')),
            actor_id=_dec_int(_get(data, 'actorId')),
            tool=_dec_string(_get(data, 'tool')),
            summary=_dec_string(_get(data, 'summary')),
            input=_copy_raw(_get(data, 'input')),
            decision=_dec_string(_get(data, 'decision')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class AssistantPageElement:
    url: str = ""
    title: str = ""
    selector: str = ""
    tag: str = ""
    text: str = ""
    html: str = ""
    rect: ElementRect | None = None
    viewport: ElementRect | None = None
    styles: dict[str, str] = field(default_factory=dict)
    component: str = ""
    framework: str = ""
    source: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.url != "": out['url'] = self.url
        if self.title != "": out['title'] = self.title
        if self.selector != "": out['selector'] = self.selector
        if self.tag != "": out['tag'] = self.tag
        if self.text != "": out['text'] = self.text
        if self.html != "": out['html'] = self.html
        if self.rect is not None: out['rect'] = (self.rect.to_wire() if self.rect is not None else None)
        if self.viewport is not None: out['viewport'] = (self.viewport.to_wire() if self.viewport is not None else None)
        if self.styles: out['styles'] = (dict(self.styles) if self.styles is not None else None)
        if self.component != "": out['component'] = self.component
        if self.framework != "": out['framework'] = self.framework
        if self.source != "": out['source'] = self.source
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantPageElement:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantPageElement")
        obj = cls(
            url=_dec_string(_get(data, 'url')),
            title=_dec_string(_get(data, 'title')),
            selector=_dec_string(_get(data, 'selector')),
            tag=_dec_string(_get(data, 'tag')),
            text=_dec_string(_get(data, 'text')),
            html=_dec_string(_get(data, 'html')),
            rect=_dec_opt_struct(ElementRect, _get(data, 'rect')),
            viewport=_dec_opt_struct(ElementRect, _get(data, 'viewport')),
            styles=_dec_str_map(_get(data, 'styles')),
            component=_dec_string(_get(data, 'component')),
            framework=_dec_string(_get(data, 'framework')),
            source=_dec_string(_get(data, 'source')),
        )
        return obj


@dataclass
class AssistantParticipant:
    id: int = 0
    name: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.name != "": out['name'] = self.name
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantParticipant:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantParticipant")
        obj = cls(
            id=_dec_int(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
        )
        return obj


@dataclass
class AssistantPreferences:
    proactive_roles: bool = False
    proactive_sops: bool = False
    steer_on_send: bool = False
    workspace_driver: str = ""
    instructions: str = ""
    skills: list[str] = field(default_factory=list)
    memory_enabled: bool = False
    memory: str = ""
    approval_review_mode: str = ""
    approval_review_model: str = ""
    approval_review_api: ApprovalReviewAPIConfig | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['proactiveRoles'] = self.proactive_roles
        out['proactiveSops'] = self.proactive_sops
        out['steerOnSend'] = self.steer_on_send
        out['workspaceDriver'] = self.workspace_driver
        out['instructions'] = self.instructions
        out['skills'] = list(self.skills)
        out['memoryEnabled'] = self.memory_enabled
        out['memory'] = self.memory
        if self.approval_review_mode != "": out['approvalReviewMode'] = self.approval_review_mode
        if self.approval_review_model != "": out['approvalReviewModel'] = self.approval_review_model
        if self.approval_review_api is not None: out['approvalReviewApi'] = (self.approval_review_api.to_wire() if self.approval_review_api is not None else None)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantPreferences:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantPreferences")
        obj = cls(
            proactive_roles=_dec_bool(_get(data, 'proactiveRoles')),
            proactive_sops=_dec_bool(_get(data, 'proactiveSops')),
            steer_on_send=_dec_bool(_get(data, 'steerOnSend')),
            workspace_driver=_dec_string(_get(data, 'workspaceDriver')),
            instructions=_dec_string(_get(data, 'instructions')),
            skills=_dec_str_list(_get(data, 'skills')),
            memory_enabled=_dec_bool(_get(data, 'memoryEnabled')),
            memory=_dec_string(_get(data, 'memory')),
            approval_review_mode=_dec_string(_get(data, 'approvalReviewMode')),
            approval_review_model=_dec_string(_get(data, 'approvalReviewModel')),
            approval_review_api=_dec_opt_struct(ApprovalReviewAPIConfig, _get(data, 'approvalReviewApi')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class AssistantProjectCredentialObservation:
    variables: list[str] = field(default_factory=list)
    updated_at: dt.datetime | None = None
    status: str = ""
    observed_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.variables: out['variables'] = list(self.variables)
        if self.updated_at is not None and self.updated_at.year > 1: out['updatedAt'] = _wire_time(self.updated_at)
        if self.status != "": out['status'] = self.status
        if self.observed_at is not None and self.observed_at.year > 1: out['observedAt'] = _wire_time(self.observed_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantProjectCredentialObservation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantProjectCredentialObservation")
        obj = cls(
            variables=_dec_str_list(_get(data, 'variables')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            status=_dec_string(_get(data, 'status')),
            observed_at=_parse_time(_get(data, 'observedAt')),
        )
        return obj


@dataclass
class AssistantReference:
    type: str = ""
    id: str = ""
    name: str = ""
    project_id: str = ""
    project_name: str = ""
    missing: bool = False
    element: AssistantPageElement | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['type'] = self.type
        out['id'] = self.id
        if self.name != "": out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.project_name != "": out['projectName'] = self.project_name
        if self.missing: out['missing'] = self.missing
        if self.element is not None: out['element'] = (self.element.to_wire() if self.element is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantReference:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantReference")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            project_name=_dec_string(_get(data, 'projectName')),
            missing=_dec_bool(_get(data, 'missing')),
            element=_dec_opt_struct(AssistantPageElement, _get(data, 'element')),
        )
        return obj


@dataclass
class AssistantSession:
    knowledge_restricted: bool = False
    knowledge_refs: list[KnowledgeRef] = field(default_factory=list)
    execution_target: AssistantExecutionTarget | None = None
    execution_target_locked: bool = False
    runtime_mode: str = ""
    source: str = ""
    task_id: str = ""
    workflow_id: str = ""
    issue_id: str = ""
    participants: list[AssistantParticipant] = field(default_factory=list)
    participants_version: int = 0
    unknown_participants: bool = False
    history_revision: int = 0
    parent_session_id: str = ""
    root_session_id: str = ""
    fork_message_index: int = 0
    shared: bool = False
    generation_status: str = ""
    generation_id: str = ""
    recent_client_request_ids: list[str] = field(default_factory=list)
    unread: bool = False
    archived: bool = False
    id: str = ""
    user_id: int = 0
    title: str = ""
    title_edited: bool = False
    title_generated: bool = False
    project_id: str = ""
    model: str = ""
    effort: str = ""
    executor: str = ""
    run_id: str = ""
    workspace_run_id: str = ""
    own_workspace_run_ids: list[str] = field(default_factory=list)
    sandbox_profile_id: str = ""
    messages: list[AssistantMessage] = field(default_factory=list)
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    project_credential_ids: list[str] = field(default_factory=list)
    project_credential_observations: dict[str, AssistantProjectCredentialObservation] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.knowledge_restricted: out['knowledgeRestricted'] = self.knowledge_restricted
        if self.knowledge_refs: out['knowledgeRefs'] = _wire_struct_list(self.knowledge_refs)
        if self.execution_target is not None: out['executionTarget'] = (self.execution_target.to_wire() if self.execution_target is not None else None)
        out['executionTargetLocked'] = self.execution_target_locked
        if self.runtime_mode != "": out['runtimeMode'] = self.runtime_mode
        if self.source != "": out['source'] = self.source
        if self.task_id != "": out['taskId'] = self.task_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        out['participants'] = _wire_struct_list(self.participants)
        if self.participants_version != 0: out['participantsVersion'] = self.participants_version
        if self.unknown_participants: out['unknownParticipants'] = self.unknown_participants
        if self.history_revision != 0: out['historyRevision'] = self.history_revision
        if self.parent_session_id != "": out['parentSessionId'] = self.parent_session_id
        if self.root_session_id != "": out['rootSessionId'] = self.root_session_id
        if self.fork_message_index != 0: out['forkMessageIndex'] = self.fork_message_index
        if self.shared: out['shared'] = self.shared
        if self.generation_status != "": out['generationStatus'] = self.generation_status
        if self.generation_id != "": out['generationId'] = self.generation_id
        if self.recent_client_request_ids: out['recentClientRequestIds'] = list(self.recent_client_request_ids)
        if self.unread: out['unread'] = self.unread
        if self.archived: out['archived'] = self.archived
        out['id'] = self.id
        if self.user_id != 0: out['userId'] = self.user_id
        out['title'] = self.title
        if self.title_edited: out['titleEdited'] = self.title_edited
        if self.title_generated: out['titleGenerated'] = self.title_generated
        if self.project_id != "": out['projectId'] = self.project_id
        if self.model != "": out['model'] = self.model
        if self.effort != "": out['effort'] = self.effort
        if self.executor != "": out['executor'] = self.executor
        if self.run_id != "": out['runId'] = self.run_id
        if self.workspace_run_id != "": out['workspaceRunId'] = self.workspace_run_id
        if self.own_workspace_run_ids: out['ownWorkspaceRunIds'] = list(self.own_workspace_run_ids)
        if self.sandbox_profile_id != "": out['sandboxProfileId'] = self.sandbox_profile_id
        if self.messages: out['messages'] = _wire_struct_list(self.messages)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.project_credential_ids: out['projectCredentialIds'] = list(self.project_credential_ids)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantSession:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantSession")
        obj = cls(
            knowledge_restricted=_dec_bool(_get(data, 'knowledgeRestricted')),
            knowledge_refs=[_dec_struct(KnowledgeRef, x) for x in _dec_list(_get(data, 'knowledgeRefs'))],
            execution_target=_dec_opt_struct(AssistantExecutionTarget, _get(data, 'executionTarget')),
            execution_target_locked=_dec_bool(_get(data, 'executionTargetLocked')),
            runtime_mode=_dec_string(_get(data, 'runtimeMode')),
            source=_dec_string(_get(data, 'source')),
            task_id=_dec_string(_get(data, 'taskId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            participants=[_dec_struct(AssistantParticipant, x) for x in _dec_list(_get(data, 'participants'))],
            participants_version=_dec_int(_get(data, 'participantsVersion')),
            unknown_participants=_dec_bool(_get(data, 'unknownParticipants')),
            history_revision=_dec_int(_get(data, 'historyRevision')),
            parent_session_id=_dec_string(_get(data, 'parentSessionId')),
            root_session_id=_dec_string(_get(data, 'rootSessionId')),
            fork_message_index=_dec_int(_get(data, 'forkMessageIndex')),
            shared=_dec_bool(_get(data, 'shared')),
            generation_status=_dec_string(_get(data, 'generationStatus')),
            generation_id=_dec_string(_get(data, 'generationId')),
            recent_client_request_ids=_dec_str_list(_get(data, 'recentClientRequestIds')),
            unread=_dec_bool(_get(data, 'unread')),
            archived=_dec_bool(_get(data, 'archived')),
            id=_dec_string(_get(data, 'id')),
            user_id=_dec_int(_get(data, 'userId')),
            title=_dec_string(_get(data, 'title')),
            title_edited=_dec_bool(_get(data, 'titleEdited')),
            title_generated=_dec_bool(_get(data, 'titleGenerated')),
            project_id=_dec_string(_get(data, 'projectId')),
            model=_dec_string(_get(data, 'model')),
            effort=_dec_string(_get(data, 'effort')),
            executor=_dec_string(_get(data, 'executor')),
            run_id=_dec_string(_get(data, 'runId')),
            workspace_run_id=_dec_string(_get(data, 'workspaceRunId')),
            own_workspace_run_ids=_dec_str_list(_get(data, 'ownWorkspaceRunIds')),
            sandbox_profile_id=_dec_string(_get(data, 'sandboxProfileId')),
            messages=[_dec_struct(AssistantMessage, x) for x in _dec_list(_get(data, 'messages'))],
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            project_credential_ids=_dec_str_list(_get(data, 'projectCredentialIds')),
        )
        return obj


@dataclass
class AssistantSteer:
    content: str = ""
    attachments: list[AssistantAttachment] = field(default_factory=list)
    references: list[AssistantReference] = field(default_factory=list)
    model: str = ""
    require_exact_model: bool = False
    effort: str = ""
    approval_mode: str = ""
    actor_id: int = 0
    actor_name: str = ""
    trigger: str = ""
    trigger_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['content'] = self.content
        if self.attachments: out['attachments'] = _wire_struct_list(self.attachments)
        if self.references: out['references'] = _wire_struct_list(self.references)
        if self.model != "": out['model'] = self.model
        if self.require_exact_model: out['requireExactModel'] = self.require_exact_model
        if self.effort != "": out['effort'] = self.effort
        if self.approval_mode != "": out['approvalMode'] = self.approval_mode
        if self.actor_id != 0: out['actorId'] = self.actor_id
        if self.actor_name != "": out['actorName'] = self.actor_name
        if self.trigger != "": out['trigger'] = self.trigger
        if self.trigger_id != "": out['triggerId'] = self.trigger_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantSteer:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantSteer")
        obj = cls(
            content=_dec_string(_get(data, 'content')),
            attachments=[_dec_struct(AssistantAttachment, x) for x in _dec_list(_get(data, 'attachments'))],
            references=[_dec_struct(AssistantReference, x) for x in _dec_list(_get(data, 'references'))],
            model=_dec_string(_get(data, 'model')),
            require_exact_model=_dec_bool(_get(data, 'requireExactModel')),
            effort=_dec_string(_get(data, 'effort')),
            approval_mode=_dec_string(_get(data, 'approvalMode')),
            actor_id=_dec_int(_get(data, 'actorId')),
            actor_name=_dec_string(_get(data, 'actorName')),
            trigger=_dec_string(_get(data, 'trigger')),
            trigger_id=_dec_string(_get(data, 'triggerId')),
        )
        return obj


@dataclass
class AssistantStreamSnapshot:
    sequence: int = 0
    answer: str = ""
    draft_message: str = ""
    draft_json: str = ""
    activity: list[AssistantActivityEvent] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sequence'] = self.sequence
        out['answer'] = self.answer
        if self.draft_message != "": out['draftMessage'] = self.draft_message
        if self.draft_json != "": out['draftJSON'] = self.draft_json
        if self.activity: out['activity'] = _wire_struct_list(self.activity)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantStreamSnapshot:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantStreamSnapshot")
        obj = cls(
            sequence=_dec_int(_get(data, 'sequence')),
            answer=_dec_string(_get(data, 'answer')),
            draft_message=_dec_string(_get(data, 'draftMessage')),
            draft_json=_dec_string(_get(data, 'draftJSON')),
            activity=[_dec_struct(AssistantActivityEvent, x) for x in _dec_list(_get(data, 'activity'))],
        )
        return obj


@dataclass
class AssistantTask:
    language: str = ""
    notifications: list[NotificationBinding] = field(default_factory=list)
    notification_snapshot: list[NotificationBinding] = field(default_factory=list)
    notification_result: str = ""
    id: str = ""
    user_id: int = 0
    name: str = ""
    prompt: str = ""
    references: list[AssistantReference] = field(default_factory=list)
    model: str = ""
    project_id: str = ""
    session_id: str = ""
    cron: str = ""
    interval_sec: int = 0
    enabled: bool = False
    last_status: str = ""
    last_error: str = ""
    last_message: str = ""
    last_run_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.language != "": out['language'] = self.language
        if self.notifications: out['notifications'] = _wire_struct_list(self.notifications)
        if self.notification_snapshot: out['notificationSnapshot'] = _wire_struct_list(self.notification_snapshot)
        if self.notification_result != "": out['notificationResult'] = self.notification_result
        out['id'] = self.id
        if self.user_id != 0: out['userId'] = self.user_id
        out['name'] = self.name
        out['prompt'] = self.prompt
        if self.references: out['references'] = _wire_struct_list(self.references)
        if self.model != "": out['model'] = self.model
        if self.project_id != "": out['projectId'] = self.project_id
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.cron != "": out['cron'] = self.cron
        if self.interval_sec != 0: out['intervalSec'] = self.interval_sec
        out['enabled'] = self.enabled
        if self.last_status != "": out['lastStatus'] = self.last_status
        if self.last_error != "": out['lastError'] = self.last_error
        if self.last_message != "": out['lastMessage'] = self.last_message
        out['lastRunAt'] = _wire_time(self.last_run_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> AssistantTask:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type AssistantTask")
        obj = cls(
            language=_dec_string(_get(data, 'language')),
            notifications=[_dec_struct(NotificationBinding, x) for x in _dec_list(_get(data, 'notifications'))],
            notification_snapshot=[_dec_struct(NotificationBinding, x) for x in _dec_list(_get(data, 'notificationSnapshot'))],
            notification_result=_dec_string(_get(data, 'notificationResult')),
            id=_dec_string(_get(data, 'id')),
            user_id=_dec_int(_get(data, 'userId')),
            name=_dec_string(_get(data, 'name')),
            prompt=_dec_string(_get(data, 'prompt')),
            references=[_dec_struct(AssistantReference, x) for x in _dec_list(_get(data, 'references'))],
            model=_dec_string(_get(data, 'model')),
            project_id=_dec_string(_get(data, 'projectId')),
            session_id=_dec_string(_get(data, 'sessionId')),
            cron=_dec_string(_get(data, 'cron')),
            interval_sec=_dec_int(_get(data, 'intervalSec')),
            enabled=_dec_bool(_get(data, 'enabled')),
            last_status=_dec_string(_get(data, 'lastStatus')),
            last_error=_dec_string(_get(data, 'lastError')),
            last_message=_dec_string(_get(data, 'lastMessage')),
            last_run_at=_parse_time(_get(data, 'lastRunAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class BotBindingChallenge:
    id: str = ""
    binding_id: str = ""
    config_id: str = ""
    channel: str = ""
    sender_mask: str = ""
    user_id: int = 0
    code_hash: str = ""
    status: str = ""
    attempts: int = 0
    expires_at: dt.datetime | None = None
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotBindingChallenge:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotBindingChallenge")
        obj = cls(
        )
        return obj


@dataclass
class BotChat:
    id: str = ""
    name: str = ""
    type: str = ""
    last_message_time: str = ""
    verified_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['type'] = self.type
        if self.last_message_time != "": out['lastMessageTime'] = self.last_message_time
        if self.verified_at is not None: out['verifiedAt'] = _wire_time_opt(self.verified_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotChat:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotChat")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            type=_dec_string(_get(data, 'type')),
            last_message_time=_dec_string(_get(data, 'lastMessageTime')),
            verified_at=_parse_time(_get(data, 'verifiedAt')),
        )
        return obj


@dataclass
class BotChatOrigin:
    id: str = ""
    config_id: str = ""
    project_id: str = ""
    conversation_id: str = ""
    chat_type: str = ""
    chat_id: str = ""
    sender_id: str = ""
    user_id: int = 0
    issue_id: str = ""
    run_id: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['configId'] = self.config_id
        out['projectId'] = self.project_id
        out['conversationId'] = self.conversation_id
        out['chatType'] = self.chat_type
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.run_id != "": out['runId'] = self.run_id
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotChatOrigin:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotChatOrigin")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            config_id=_dec_string(_get(data, 'configId')),
            project_id=_dec_string(_get(data, 'projectId')),
            conversation_id=_dec_string(_get(data, 'conversationId')),
            chat_type=_dec_string(_get(data, 'chatType')),
            issue_id=_dec_string(_get(data, 'issueId')),
            run_id=_dec_string(_get(data, 'runId')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class BotClarifyAnswer:
    sender: str = ""
    name: str = ""
    text: str = ""
    at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sender'] = self.sender
        out['name'] = self.name
        out['text'] = self.text
        out['at'] = _wire_time(self.at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotClarifyAnswer:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotClarifyAnswer")
        obj = cls(
            sender=_dec_string(_get(data, 'sender')),
            name=_dec_string(_get(data, 'name')),
            text=_dec_string(_get(data, 'text')),
            at=_parse_time(_get(data, 'at')),
        )
        return obj


@dataclass
class BotClarifyPending:
    id: str = ""
    sender: str = ""
    name: str = ""
    text: str = ""
    n: int = 0
    at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['sender'] = self.sender
        out['name'] = self.name
        out['text'] = self.text
        out['n'] = self.n
        out['at'] = _wire_time(self.at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotClarifyPending:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotClarifyPending")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            sender=_dec_string(_get(data, 'sender')),
            name=_dec_string(_get(data, 'name')),
            text=_dec_string(_get(data, 'text')),
            n=_dec_int(_get(data, 'n')),
            at=_parse_time(_get(data, 'at')),
        )
        return obj


@dataclass
class BotClarifyQuestion:
    n: int = 0
    id: str = ""
    question: str = ""
    options: list[str] = field(default_factory=list)
    answers: list[BotClarifyAnswer] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['n'] = self.n
        if self.id != "": out['id'] = self.id
        out['question'] = self.question
        if self.options: out['options'] = list(self.options)
        if self.answers: out['answers'] = _wire_struct_list(self.answers)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotClarifyQuestion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotClarifyQuestion")
        obj = cls(
            n=_dec_int(_get(data, 'n')),
            id=_dec_string(_get(data, 'id')),
            question=_dec_string(_get(data, 'question')),
            options=_dec_str_list(_get(data, 'options')),
            answers=[_dec_struct(BotClarifyAnswer, x) for x in _dec_list(_get(data, 'answers'))],
        )
        return obj


@dataclass
class BotClarifySession:
    id: str = ""
    config_id: str = ""
    project_id: str = ""
    conversation_id: str = ""
    chat_type: str = ""
    chat_id: str = ""
    issue_id: str = ""
    starter_sender: str = ""
    starter_user_id: int = 0
    status: str = ""
    round: int = 0
    language: str = ""
    round_message: str = ""
    questions: list[BotClarifyQuestion] = field(default_factory=list)
    general: list[BotClarifyAnswer] = field(default_factory=list)
    pending: list[BotClarifyPending] = field(default_factory=list)
    summary: str = ""
    error: str = ""
    last_answer_at: dt.datetime | None = None
    last_activity_at: dt.datetime | None = None
    version: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['configId'] = self.config_id
        out['projectId'] = self.project_id
        out['conversationId'] = self.conversation_id
        out['chatType'] = self.chat_type
        out['issueId'] = self.issue_id
        out['starterUserId'] = self.starter_user_id
        out['status'] = self.status
        out['round'] = self.round
        if self.language != "": out['language'] = self.language
        if self.questions: out['questions'] = _wire_struct_list(self.questions)
        if self.general: out['general'] = _wire_struct_list(self.general)
        if self.pending: out['pending'] = _wire_struct_list(self.pending)
        if self.summary != "": out['summary'] = self.summary
        if self.error != "": out['error'] = self.error
        if self.last_answer_at is not None: out['lastAnswerAt'] = _wire_time_opt(self.last_answer_at)
        out['lastActivityAt'] = _wire_time(self.last_activity_at)
        out['version'] = self.version
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotClarifySession:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotClarifySession")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            config_id=_dec_string(_get(data, 'configId')),
            project_id=_dec_string(_get(data, 'projectId')),
            conversation_id=_dec_string(_get(data, 'conversationId')),
            chat_type=_dec_string(_get(data, 'chatType')),
            issue_id=_dec_string(_get(data, 'issueId')),
            starter_user_id=_dec_int(_get(data, 'starterUserId')),
            status=_dec_string(_get(data, 'status')),
            round=_dec_int(_get(data, 'round')),
            language=_dec_string(_get(data, 'language')),
            questions=[_dec_struct(BotClarifyQuestion, x) for x in _dec_list(_get(data, 'questions'))],
            general=[_dec_struct(BotClarifyAnswer, x) for x in _dec_list(_get(data, 'general'))],
            pending=[_dec_struct(BotClarifyPending, x) for x in _dec_list(_get(data, 'pending'))],
            summary=_dec_string(_get(data, 'summary')),
            error=_dec_string(_get(data, 'error')),
            last_answer_at=_parse_time(_get(data, 'lastAnswerAt')),
            last_activity_at=_parse_time(_get(data, 'lastActivityAt')),
            version=_dec_int(_get(data, 'version')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class BotConnection:
    bot_id: str = ""
    owner: str = ""
    lease_until: dt.datetime | None = None
    lease_until_us: int = 0
    epoch: int = 0
    owner_changes: int = 0
    last_event_at: dt.datetime | None = None
    auth_failures: int = 0
    ignored_group_messages: int = 0
    state: str = ""
    last_error: str = ""
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['botId'] = self.bot_id
        out['epoch'] = self.epoch
        out['ownerChanges'] = self.owner_changes
        if self.last_event_at is not None: out['lastEventAt'] = _wire_time_opt(self.last_event_at)
        out['authFailures'] = self.auth_failures
        out['ignoredGroupMessages'] = self.ignored_group_messages
        out['state'] = self.state
        if self.last_error != "": out['lastError'] = self.last_error
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotConnection:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotConnection")
        obj = cls(
            bot_id=_dec_string(_get(data, 'botId')),
            epoch=_dec_int(_get(data, 'epoch')),
            owner_changes=_dec_int(_get(data, 'ownerChanges')),
            last_event_at=_parse_time(_get(data, 'lastEventAt')),
            auth_failures=_dec_int(_get(data, 'authFailures')),
            ignored_group_messages=_dec_int(_get(data, 'ignoredGroupMessages')),
            state=_dec_string(_get(data, 'state')),
            last_error=_dec_string(_get(data, 'lastError')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class BotConversation:
    id: str = ""
    bot_id: str = ""
    chat_id: str = ""
    chat_type: str = ""
    session_id: str = ""
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['botId'] = self.bot_id
        out['chatId'] = self.chat_id
        out['chatType'] = self.chat_type
        out['sessionId'] = self.session_id
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotConversation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotConversation")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            bot_id=_dec_string(_get(data, 'botId')),
            chat_id=_dec_string(_get(data, 'chatId')),
            chat_type=_dec_string(_get(data, 'chatType')),
            session_id=_dec_string(_get(data, 'sessionId')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class BotDraftSOP:
    index: int = 0
    workflow_id: str = ""
    default_name: str = ""
    workflows: list[BotDraftSOPOption] = field(default_factory=list)
    repository_id: str = ""
    default_repository_name: str = ""
    repositories: list[BotDraftSOPOption] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['index'] = self.index
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        out['defaultName'] = self.default_name
        out['workflows'] = _wire_struct_list(self.workflows)
        if self.repository_id != "": out['repositoryId'] = self.repository_id
        if self.default_repository_name != "": out['defaultRepositoryName'] = self.default_repository_name
        if self.repositories: out['repositories'] = _wire_struct_list(self.repositories)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotDraftSOP:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotDraftSOP")
        obj = cls(
            index=_dec_int(_get(data, 'index')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            default_name=_dec_string(_get(data, 'defaultName')),
            workflows=[_dec_struct(BotDraftSOPOption, x) for x in _dec_list(_get(data, 'workflows'))],
            repository_id=_dec_string(_get(data, 'repositoryId')),
            default_repository_name=_dec_string(_get(data, 'defaultRepositoryName')),
            repositories=[_dec_struct(BotDraftSOPOption, x) for x in _dec_list(_get(data, 'repositories'))],
        )
        return obj


@dataclass
class BotDraftSOPOption:
    id: str = ""
    name: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotDraftSOPOption:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotDraftSOPOption")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
        )
        return obj


@dataclass
class BotInteraction:
    id: str = ""
    bot_id: str = ""
    conversation_id: str = ""
    session_id: str = ""
    sender_id: str = ""
    sender_name: str = ""
    request_id: str = ""
    content: str = ""
    quote: str = ""
    action: str = ""
    card_task_id: str = ""
    delivery_id: str = ""
    status: str = ""
    reply: str = ""
    last_error: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    project_id: str = ""
    lease_owner: str = ""
    lease_epoch: int = 0
    config_version: int = 0
    platform_event_id: str = ""
    platform_message_id: str = ""
    msg_type: str = ""
    content_length: int = 0
    reply_route: str = ""
    route_expires_at_us: int = 0
    send_key: str = ""
    delivery_generation: int = 0
    send_started_at_us: int = 0
    send_attempts: int = 0
    undelivered_retries: int = 0
    next_send_at_us: int = 0
    send_lease_until_us: int = 0
    resent_by: int = 0
    confirmed_by: int = 0
    confirmed_at: dt.datetime | None = None
    receipt_source: str = ""
    terminal_reason: str = ""
    send_route: str = ""
    reply_to: str = ""
    push_resend_available: bool = False
    last_action_key: str = ""
    body_purged_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['botId'] = self.bot_id
        out['conversationId'] = self.conversation_id
        out['sessionId'] = self.session_id
        out['senderId'] = self.sender_id
        if self.sender_name != "": out['senderName'] = self.sender_name
        out['content'] = self.content
        if self.quote != "": out['quote'] = self.quote
        if self.action != "": out['action'] = self.action
        if self.card_task_id != "": out['cardTaskId'] = self.card_task_id
        if self.delivery_id != "": out['deliveryId'] = self.delivery_id
        out['status'] = self.status
        if self.reply != "": out['reply'] = self.reply
        if self.last_error != "": out['lastError'] = self.last_error
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.project_id != "": out['projectId'] = self.project_id
        if self.config_version != 0: out['configVersion'] = self.config_version
        if self.platform_event_id != "": out['platformEventId'] = self.platform_event_id
        if self.platform_message_id != "": out['platformMessageId'] = self.platform_message_id
        if self.msg_type != "": out['msgType'] = self.msg_type
        if self.content_length != 0: out['contentLength'] = self.content_length
        out['deliveryGeneration'] = self.delivery_generation
        out['sendAttempts'] = self.send_attempts
        if self.resent_by != 0: out['resentBy'] = self.resent_by
        if self.confirmed_by != 0: out['confirmedBy'] = self.confirmed_by
        if self.confirmed_at is not None: out['confirmedAt'] = _wire_time_opt(self.confirmed_at)
        if self.receipt_source != "": out['receiptSource'] = self.receipt_source
        if self.terminal_reason != "": out['terminalReason'] = self.terminal_reason
        if self.send_route != "": out['sendRoute'] = self.send_route
        if self.push_resend_available: out['pushResendAvailable'] = self.push_resend_available
        if self.body_purged_at is not None: out['bodyPurgedAt'] = _wire_time_opt(self.body_purged_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotInteraction:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotInteraction")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            bot_id=_dec_string(_get(data, 'botId')),
            conversation_id=_dec_string(_get(data, 'conversationId')),
            session_id=_dec_string(_get(data, 'sessionId')),
            sender_id=_dec_string(_get(data, 'senderId')),
            sender_name=_dec_string(_get(data, 'senderName')),
            content=_dec_string(_get(data, 'content')),
            quote=_dec_string(_get(data, 'quote')),
            action=_dec_string(_get(data, 'action')),
            card_task_id=_dec_string(_get(data, 'cardTaskId')),
            delivery_id=_dec_string(_get(data, 'deliveryId')),
            status=_dec_string(_get(data, 'status')),
            reply=_dec_string(_get(data, 'reply')),
            last_error=_dec_string(_get(data, 'lastError')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            project_id=_dec_string(_get(data, 'projectId')),
            config_version=_dec_int(_get(data, 'configVersion')),
            platform_event_id=_dec_string(_get(data, 'platformEventId')),
            platform_message_id=_dec_string(_get(data, 'platformMessageId')),
            msg_type=_dec_string(_get(data, 'msgType')),
            content_length=_dec_int(_get(data, 'contentLength')),
            delivery_generation=_dec_int(_get(data, 'deliveryGeneration')),
            send_attempts=_dec_int(_get(data, 'sendAttempts')),
            resent_by=_dec_int(_get(data, 'resentBy')),
            confirmed_by=_dec_int(_get(data, 'confirmedBy')),
            confirmed_at=_parse_time(_get(data, 'confirmedAt')),
            receipt_source=_dec_string(_get(data, 'receiptSource')),
            terminal_reason=_dec_string(_get(data, 'terminalReason')),
            send_route=_dec_string(_get(data, 'sendRoute')),
            push_resend_available=_dec_bool(_get(data, 'pushResendAvailable')),
            body_purged_at=_parse_time(_get(data, 'bodyPurgedAt')),
        )
        return obj


@dataclass
class BotMentions:
    user_ids: list[str] = field(default_factory=list)
    mobiles: list[str] = field(default_factory=list)
    all: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.user_ids: out['userIds'] = list(self.user_ids)
        if self.mobiles: out['mobiles'] = list(self.mobiles)
        if self.all: out['all'] = self.all
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotMentions:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotMentions")
        obj = cls(
            user_ids=_dec_str_list(_get(data, 'userIds')),
            mobiles=_dec_str_list(_get(data, 'mobiles')),
            all=_dec_bool(_get(data, 'all')),
        )
        return obj


@dataclass
class BotPendingDraft:
    id: str = ""
    config_id: str = ""
    identity_scope: str = ""
    sender_id: str = ""
    project_id: str = ""
    user_id: int = 0
    interaction_id: str = ""
    summary: str = ""
    drafts: str = ""
    status: str = ""
    exec_key: str = ""
    result: str = ""
    reason: str = ""
    expires_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    executed_at: dt.datetime | None = None
    sop: BotDraftSOP | None = None
    choice: str = ""
    repo_choice: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['configId'] = self.config_id
        out['projectId'] = self.project_id
        out['summary'] = self.summary
        out['status'] = self.status
        if self.result != "": out['result'] = self.result
        if self.reason != "": out['reason'] = self.reason
        out['expiresAt'] = _wire_time(self.expires_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.executed_at is not None: out['executedAt'] = _wire_time_opt(self.executed_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotPendingDraft:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotPendingDraft")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            config_id=_dec_string(_get(data, 'configId')),
            project_id=_dec_string(_get(data, 'projectId')),
            summary=_dec_string(_get(data, 'summary')),
            status=_dec_string(_get(data, 'status')),
            result=_dec_string(_get(data, 'result')),
            reason=_dec_string(_get(data, 'reason')),
            expires_at=_parse_time(_get(data, 'expiresAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            executed_at=_parse_time(_get(data, 'executedAt')),
        )
        return obj


@dataclass
class BotUserBinding:
    id: str = ""
    bot_id: str = ""
    config_id: str = ""
    channel: str = ""
    bot_name: str = ""
    guide_window_start: dt.datetime | None = None
    guide_count: int = 0
    last_link_at: dt.datetime | None = None
    sender_id: str = ""
    sender_name: str = ""
    target_verified_at: dt.datetime | None = None
    user_id: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['botId'] = self.bot_id
        if self.config_id != "": out['configId'] = self.config_id
        if self.channel != "": out['channel'] = self.channel
        if self.bot_name != "": out['botName'] = self.bot_name
        out['senderId'] = self.sender_id
        if self.sender_name != "": out['senderName'] = self.sender_name
        if self.target_verified_at is not None: out['targetVerifiedAt'] = _wire_time_opt(self.target_verified_at)
        out['userId'] = self.user_id
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BotUserBinding:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BotUserBinding")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            bot_id=_dec_string(_get(data, 'botId')),
            config_id=_dec_string(_get(data, 'configId')),
            channel=_dec_string(_get(data, 'channel')),
            bot_name=_dec_string(_get(data, 'botName')),
            sender_id=_dec_string(_get(data, 'senderId')),
            sender_name=_dec_string(_get(data, 'senderName')),
            target_verified_at=_parse_time(_get(data, 'targetVerifiedAt')),
            user_id=_dec_int(_get(data, 'userId')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class BranchMRQuery:
    project_id: str = ""
    remote_project: str = ""
    source_branch: str = ""
    target_branch: str = ""
    git_token: str = ""
    responsible_user_id: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['ProjectID'] = self.project_id
        out['RemoteProject'] = self.remote_project
        out['SourceBranch'] = self.source_branch
        out['TargetBranch'] = self.target_branch
        out['GitToken'] = self.git_token
        out['ResponsibleUserID'] = self.responsible_user_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BranchMRQuery:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BranchMRQuery")
        obj = cls(
            project_id=_dec_string(_get(data, 'ProjectID')),
            remote_project=_dec_string(_get(data, 'RemoteProject')),
            source_branch=_dec_string(_get(data, 'SourceBranch')),
            target_branch=_dec_string(_get(data, 'TargetBranch')),
            git_token=_dec_string(_get(data, 'GitToken')),
            responsible_user_id=_dec_int(_get(data, 'ResponsibleUserID')),
        )
        return obj


@dataclass
class BrowserElement:
    ref: str = ""
    role: str = ""
    name: str = ""
    value: str = ""
    checked: bool = False
    disabled: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['ref'] = self.ref
        out['role'] = self.role
        if self.name != "": out['name'] = self.name
        if self.value != "": out['value'] = self.value
        if self.checked: out['checked'] = self.checked
        if self.disabled: out['disabled'] = self.disabled
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserElement:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserElement")
        obj = cls(
            ref=_dec_string(_get(data, 'ref')),
            role=_dec_string(_get(data, 'role')),
            name=_dec_string(_get(data, 'name')),
            value=_dec_string(_get(data, 'value')),
            checked=_dec_bool(_get(data, 'checked')),
            disabled=_dec_bool(_get(data, 'disabled')),
        )
        return obj


@dataclass
class BrowserHTTPRequest:
    port: int = 0
    method: str = ""
    path: str = ""
    header: dict[str, list[str]] = field(default_factory=dict)
    body: bytes | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['port'] = self.port
        out['method'] = self.method
        out['path'] = self.path
        if self.header: out['header'] = ({k: list(vs) for k, vs in self.header.items()} if self.header is not None else None)
        if self.body: out['body'] = _wire_bytes(self.body)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserHTTPRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserHTTPRequest")
        obj = cls(
            port=_dec_int(_get(data, 'port')),
            method=_dec_string(_get(data, 'method')),
            path=_dec_string(_get(data, 'path')),
            header=_dec_str_list_map(_get(data, 'header')),
            body=_parse_bytes(_get(data, 'body')),
        )
        return obj


@dataclass
class BrowserHTTPResponse:
    status: int = 0
    header: dict[str, list[str]] = field(default_factory=dict)
    body: bytes | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['status'] = self.status
        if self.header: out['header'] = ({k: list(vs) for k, vs in self.header.items()} if self.header is not None else None)
        if self.body: out['body'] = _wire_bytes(self.body)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserHTTPResponse:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserHTTPResponse")
        obj = cls(
            status=_dec_int(_get(data, 'status')),
            header=_dec_str_list_map(_get(data, 'header')),
            body=_parse_bytes(_get(data, 'body')),
        )
        return obj


@dataclass
class BrowserInputEvent:
    type: str = ""
    action: str = ""
    x: float = 0
    y: float = 0
    button: str = ""
    buttons: int = 0
    click_count: int = 0
    modifiers: int = 0
    delta_x: float = 0
    delta_y: float = 0
    key: str = ""
    code: str = ""
    key_code: int = 0
    text: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['type'] = self.type
        if self.action != "": out['action'] = self.action
        if self.x != 0: out['x'] = self.x
        if self.y != 0: out['y'] = self.y
        if self.button != "": out['button'] = self.button
        if self.buttons != 0: out['buttons'] = self.buttons
        if self.click_count != 0: out['clickCount'] = self.click_count
        if self.modifiers != 0: out['modifiers'] = self.modifiers
        if self.delta_x != 0: out['deltaX'] = self.delta_x
        if self.delta_y != 0: out['deltaY'] = self.delta_y
        if self.key != "": out['key'] = self.key
        if self.code != "": out['code'] = self.code
        if self.key_code != 0: out['keyCode'] = self.key_code
        if self.text != "": out['text'] = self.text
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserInputEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserInputEvent")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            action=_dec_string(_get(data, 'action')),
            x=_dec_float(_get(data, 'x')),
            y=_dec_float(_get(data, 'y')),
            button=_dec_string(_get(data, 'button')),
            buttons=_dec_int(_get(data, 'buttons')),
            click_count=_dec_int(_get(data, 'clickCount')),
            modifiers=_dec_int(_get(data, 'modifiers')),
            delta_x=_dec_float(_get(data, 'deltaX')),
            delta_y=_dec_float(_get(data, 'deltaY')),
            key=_dec_string(_get(data, 'key')),
            code=_dec_string(_get(data, 'code')),
            key_code=_dec_int(_get(data, 'keyCode')),
            text=_dec_string(_get(data, 'text')),
        )
        return obj


@dataclass
class ElementRect:
    x: float = 0
    y: float = 0
    width: float = 0
    height: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.x != 0: out['x'] = self.x
        if self.y != 0: out['y'] = self.y
        out['width'] = self.width
        out['height'] = self.height
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ElementRect:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ElementRect")
        obj = cls(
            x=_dec_float(_get(data, 'x')),
            y=_dec_float(_get(data, 'y')),
            width=_dec_float(_get(data, 'width')),
            height=_dec_float(_get(data, 'height')),
        )
        return obj


@dataclass
class BrowserInspection:
    label: str = ""
    rect: ElementRect = field(default_factory=ElementRect)
    viewport: ElementRect = field(default_factory=ElementRect)
    element: AssistantPageElement | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['label'] = self.label
        out['rect'] = _wire_struct(self.rect)
        out['viewport'] = _wire_struct(self.viewport)
        if self.element is not None: out['element'] = (self.element.to_wire() if self.element is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserInspection:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserInspection")
        obj = cls(
            label=_dec_string(_get(data, 'label')),
            rect=_dec_struct(ElementRect, _get(data, 'rect')),
            viewport=_dec_struct(ElementRect, _get(data, 'viewport')),
            element=_dec_opt_struct(AssistantPageElement, _get(data, 'element')),
        )
        return obj


@dataclass
class BrowserPoint:
    x: float = 0
    y: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['x'] = self.x
        out['y'] = self.y
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserPoint")
        obj = cls(
            x=_dec_float(_get(data, 'x')),
            y=_dec_float(_get(data, 'y')),
        )
        return obj


@dataclass
class BrowserRequest:
    operation: str = ""
    after: int = 0
    wait_ms: int = 0
    url: str = ""
    target_id: str = ""
    width: int = 0
    height: int = 0
    frame_width: int = 0
    events: list[BrowserInputEvent] = field(default_factory=list)
    ref: str = ""
    text: str = ""
    key: str = ""
    submit: bool = False
    with_snapshot: bool = False
    ensure: bool = False
    http: BrowserHTTPRequest | None = None
    file: str = ""
    point: BrowserPoint | None = None
    detail: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['operation'] = self.operation
        if self.after != 0: out['after'] = self.after
        if self.wait_ms != 0: out['waitMs'] = self.wait_ms
        if self.url != "": out['url'] = self.url
        if self.target_id != "": out['targetId'] = self.target_id
        if self.width != 0: out['width'] = self.width
        if self.height != 0: out['height'] = self.height
        if self.frame_width != 0: out['frameWidth'] = self.frame_width
        if self.events: out['events'] = _wire_struct_list(self.events)
        if self.ref != "": out['ref'] = self.ref
        if self.text != "": out['text'] = self.text
        if self.key != "": out['key'] = self.key
        if self.submit: out['submit'] = self.submit
        if self.with_snapshot: out['withSnapshot'] = self.with_snapshot
        if self.ensure: out['ensure'] = self.ensure
        if self.http is not None: out['http'] = (self.http.to_wire() if self.http is not None else None)
        if self.file != "": out['file'] = self.file
        if self.point is not None: out['point'] = (self.point.to_wire() if self.point is not None else None)
        if self.detail: out['detail'] = self.detail
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserRequest")
        obj = cls(
            operation=_dec_string(_get(data, 'operation')),
            after=_dec_int(_get(data, 'after')),
            wait_ms=_dec_int(_get(data, 'waitMs')),
            url=_dec_string(_get(data, 'url')),
            target_id=_dec_string(_get(data, 'targetId')),
            width=_dec_int(_get(data, 'width')),
            height=_dec_int(_get(data, 'height')),
            frame_width=_dec_int(_get(data, 'frameWidth')),
            events=[_dec_struct(BrowserInputEvent, x) for x in _dec_list(_get(data, 'events'))],
            ref=_dec_string(_get(data, 'ref')),
            text=_dec_string(_get(data, 'text')),
            key=_dec_string(_get(data, 'key')),
            submit=_dec_bool(_get(data, 'submit')),
            with_snapshot=_dec_bool(_get(data, 'withSnapshot')),
            ensure=_dec_bool(_get(data, 'ensure')),
            http=_dec_opt_struct(BrowserHTTPRequest, _get(data, 'http')),
            file=_dec_string(_get(data, 'file')),
            point=_dec_opt_struct(BrowserPoint, _get(data, 'point')),
            detail=_dec_bool(_get(data, 'detail')),
        )
        return obj


@dataclass
class BrowserSnapshot:
    text: str = ""
    truncated: bool = False
    elements: list[BrowserElement] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['text'] = self.text
        if self.truncated: out['truncated'] = self.truncated
        out['elements'] = _wire_struct_list(self.elements)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserSnapshot:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserSnapshot")
        obj = cls(
            text=_dec_string(_get(data, 'text')),
            truncated=_dec_bool(_get(data, 'truncated')),
            elements=[_dec_struct(BrowserElement, x) for x in _dec_list(_get(data, 'elements'))],
        )
        return obj


@dataclass
class BrowserState:
    available: bool = False
    reason: str = ""
    kind: str = ""
    seq: int = 0
    frame: str = ""
    width: float = 0
    height: float = 0
    url: str = ""
    title: str = ""
    scroll_x: float = 0
    scroll_y: float = 0
    content_width: float = 0
    content_height: float = 0
    can_go_back: bool = False
    can_go_forward: bool = False
    tabs: list[BrowserTab] = field(default_factory=list)
    snapshot: BrowserSnapshot | None = None
    http: BrowserHTTPResponse | None = None
    inspect: BrowserInspection | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['available'] = self.available
        if self.reason != "": out['reason'] = self.reason
        if self.kind != "": out['kind'] = self.kind
        out['seq'] = self.seq
        if self.frame != "": out['frame'] = self.frame
        if self.width != 0: out['width'] = self.width
        if self.height != 0: out['height'] = self.height
        if self.url != "": out['url'] = self.url
        if self.title != "": out['title'] = self.title
        if self.scroll_x != 0: out['scrollX'] = self.scroll_x
        if self.scroll_y != 0: out['scrollY'] = self.scroll_y
        if self.content_width != 0: out['contentWidth'] = self.content_width
        if self.content_height != 0: out['contentHeight'] = self.content_height
        if self.can_go_back: out['canGoBack'] = self.can_go_back
        if self.can_go_forward: out['canGoForward'] = self.can_go_forward
        if self.tabs: out['tabs'] = _wire_struct_list(self.tabs)
        if self.snapshot is not None: out['snapshot'] = (self.snapshot.to_wire() if self.snapshot is not None else None)
        if self.http is not None: out['http'] = (self.http.to_wire() if self.http is not None else None)
        if self.inspect is not None: out['inspect'] = (self.inspect.to_wire() if self.inspect is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserState:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserState")
        obj = cls(
            available=_dec_bool(_get(data, 'available')),
            reason=_dec_string(_get(data, 'reason')),
            kind=_dec_string(_get(data, 'kind')),
            seq=_dec_int(_get(data, 'seq')),
            frame=_dec_string(_get(data, 'frame')),
            width=_dec_float(_get(data, 'width')),
            height=_dec_float(_get(data, 'height')),
            url=_dec_string(_get(data, 'url')),
            title=_dec_string(_get(data, 'title')),
            scroll_x=_dec_float(_get(data, 'scrollX')),
            scroll_y=_dec_float(_get(data, 'scrollY')),
            content_width=_dec_float(_get(data, 'contentWidth')),
            content_height=_dec_float(_get(data, 'contentHeight')),
            can_go_back=_dec_bool(_get(data, 'canGoBack')),
            can_go_forward=_dec_bool(_get(data, 'canGoForward')),
            tabs=[_dec_struct(BrowserTab, x) for x in _dec_list(_get(data, 'tabs'))],
            snapshot=_dec_opt_struct(BrowserSnapshot, _get(data, 'snapshot')),
            http=_dec_opt_struct(BrowserHTTPResponse, _get(data, 'http')),
            inspect=_dec_opt_struct(BrowserInspection, _get(data, 'inspect')),
        )
        return obj


@dataclass
class BrowserTab:
    id: str = ""
    title: str = ""
    url: str = ""
    active: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['title'] = self.title
        out['url'] = self.url
        if self.active: out['active'] = self.active
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BrowserTab:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BrowserTab")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            title=_dec_string(_get(data, 'title')),
            url=_dec_string(_get(data, 'url')),
            active=_dec_bool(_get(data, 'active')),
        )
        return obj


@dataclass
class BusinessDeliveryMetrics:
    completion_to_merge_samples: int = 0
    average_completion_to_merge_ms: int = 0
    completion_to_merge_missing_issues: int = 0
    merged_before_completion_issues: int = 0
    completion_to_merge_missing_mrs: int = 0
    merged_before_completion_mrs: int = 0
    completed_issues: int = 0
    merged_mrs: int = 0
    merged_mrs_missing_time: int = 0
    completion_time_missing_issues: int = 0
    estimated_completion_issues: int = 0
    cycle_samples: int = 0
    average_cycle_duration_ms: int = 0
    execution_samples: int = 0
    average_execution_duration_ms: int = 0
    p50_cycle_duration_ms: int = 0
    p95_cycle_duration_ms: int = 0
    completed_tokens: int = 0
    average_tokens_per_completed_issue: int = 0
    latest_completed_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['completionToMergeSamples'] = self.completion_to_merge_samples
        out['averageCompletionToMergeMs'] = self.average_completion_to_merge_ms
        out['completionToMergeMissingIssues'] = self.completion_to_merge_missing_issues
        out['mergedBeforeCompletionIssues'] = self.merged_before_completion_issues
        out['completionToMergeMissingMrs'] = self.completion_to_merge_missing_mrs
        out['mergedBeforeCompletionMrs'] = self.merged_before_completion_mrs
        out['completedIssues'] = self.completed_issues
        out['mergedMrs'] = self.merged_mrs
        out['mergedMrsMissingTime'] = self.merged_mrs_missing_time
        out['completionTimeMissingIssues'] = self.completion_time_missing_issues
        out['estimatedCompletionIssues'] = self.estimated_completion_issues
        out['cycleSamples'] = self.cycle_samples
        out['averageCycleDurationMs'] = self.average_cycle_duration_ms
        out['executionSamples'] = self.execution_samples
        out['averageExecutionDurationMs'] = self.average_execution_duration_ms
        out['p50CycleDurationMs'] = self.p50_cycle_duration_ms
        out['p95CycleDurationMs'] = self.p95_cycle_duration_ms
        out['completedTokens'] = self.completed_tokens
        out['averageTokensPerCompletedIssue'] = self.average_tokens_per_completed_issue
        if self.latest_completed_at is not None: out['latestCompletedAt'] = _wire_time_opt(self.latest_completed_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDeliveryMetrics:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDeliveryMetrics")
        obj = cls(
            completion_to_merge_samples=_dec_int(_get(data, 'completionToMergeSamples')),
            average_completion_to_merge_ms=_dec_int(_get(data, 'averageCompletionToMergeMs')),
            completion_to_merge_missing_issues=_dec_int(_get(data, 'completionToMergeMissingIssues')),
            merged_before_completion_issues=_dec_int(_get(data, 'mergedBeforeCompletionIssues')),
            completion_to_merge_missing_mrs=_dec_int(_get(data, 'completionToMergeMissingMrs')),
            merged_before_completion_mrs=_dec_int(_get(data, 'mergedBeforeCompletionMrs')),
            completed_issues=_dec_int(_get(data, 'completedIssues')),
            merged_mrs=_dec_int(_get(data, 'mergedMrs')),
            merged_mrs_missing_time=_dec_int(_get(data, 'mergedMrsMissingTime')),
            completion_time_missing_issues=_dec_int(_get(data, 'completionTimeMissingIssues')),
            estimated_completion_issues=_dec_int(_get(data, 'estimatedCompletionIssues')),
            cycle_samples=_dec_int(_get(data, 'cycleSamples')),
            average_cycle_duration_ms=_dec_int(_get(data, 'averageCycleDurationMs')),
            execution_samples=_dec_int(_get(data, 'executionSamples')),
            average_execution_duration_ms=_dec_int(_get(data, 'averageExecutionDurationMs')),
            p50_cycle_duration_ms=_dec_int(_get(data, 'p50CycleDurationMs')),
            p95_cycle_duration_ms=_dec_int(_get(data, 'p95CycleDurationMs')),
            completed_tokens=_dec_int(_get(data, 'completedTokens')),
            average_tokens_per_completed_issue=_dec_int(_get(data, 'averageTokensPerCompletedIssue')),
            latest_completed_at=_parse_time(_get(data, 'latestCompletedAt')),
        )
        return obj


@dataclass
class BusinessDeliveryTrendPoint:
    date: str = ""
    completed_issues: int = 0
    merged_mrs: int = 0
    cycle_samples: int = 0
    average_cycle_duration_ms: int = 0
    execution_samples: int = 0
    average_execution_duration_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['date'] = self.date
        out['completedIssues'] = self.completed_issues
        out['mergedMrs'] = self.merged_mrs
        out['cycleSamples'] = self.cycle_samples
        out['averageCycleDurationMs'] = self.average_cycle_duration_ms
        out['executionSamples'] = self.execution_samples
        out['averageExecutionDurationMs'] = self.average_execution_duration_ms
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDeliveryTrendPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDeliveryTrendPoint")
        obj = cls(
            date=_dec_string(_get(data, 'date')),
            completed_issues=_dec_int(_get(data, 'completedIssues')),
            merged_mrs=_dec_int(_get(data, 'mergedMrs')),
            cycle_samples=_dec_int(_get(data, 'cycleSamples')),
            average_cycle_duration_ms=_dec_int(_get(data, 'averageCycleDurationMs')),
            execution_samples=_dec_int(_get(data, 'executionSamples')),
            average_execution_duration_ms=_dec_int(_get(data, 'averageExecutionDurationMs')),
        )
        return obj


@dataclass
class BusinessDomain:
    id: str = ""
    name: str = ""
    description: str = ""
    active: bool = False
    manager_ids: list[int] = field(default_factory=list)
    viewer_ids: list[int] = field(default_factory=list)
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['description'] = self.description
        out['active'] = self.active
        out['managerIds'] = list(self.manager_ids)
        out['viewerIds'] = list(self.viewer_ids)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDomain:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDomain")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            description=_dec_string(_get(data, 'description')),
            active=_dec_bool(_get(data, 'active')),
            manager_ids=_dec_int_list(_get(data, 'managerIds')),
            viewer_ids=_dec_int_list(_get(data, 'viewerIds')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class BusinessDomainAssignment:
    id: int = 0
    project_id: str = ""
    from_domain_id: str = ""
    to_domain_id: str = ""
    actor_id: int = 0
    reason: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['fromDomainId'] = self.from_domain_id
        out['toDomainId'] = self.to_domain_id
        out['actorId'] = self.actor_id
        out['reason'] = self.reason
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDomainAssignment:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDomainAssignment")
        obj = cls(
            id=_dec_int(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            from_domain_id=_dec_string(_get(data, 'fromDomainId')),
            to_domain_id=_dec_string(_get(data, 'toDomainId')),
            actor_id=_dec_int(_get(data, 'actorId')),
            reason=_dec_string(_get(data, 'reason')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class BusinessDomainProjectUsage:
    project_id: str = ""
    runs: int = 0
    success: int = 0
    failed: int = 0
    tokens: int = 0
    unique_issues: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    cost_known: bool = False
    name: str = ""
    business_domain_id: str = ""
    delivery_metrics: BusinessDeliveryMetrics = field(default_factory=BusinessDeliveryMetrics)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['projectId'] = self.project_id
        out['runs'] = self.runs
        out['success'] = self.success
        out['failed'] = self.failed
        out['tokens'] = self.tokens
        out['uniqueIssues'] = self.unique_issues
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['costKnown'] = self.cost_known
        out['name'] = self.name
        out['businessDomainId'] = self.business_domain_id
        out['deliveryMetrics'] = _wire_struct(self.delivery_metrics)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDomainProjectUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDomainProjectUsage")
        obj = cls(
            project_id=_dec_string(_get(data, 'projectId')),
            runs=_dec_int(_get(data, 'runs')),
            success=_dec_int(_get(data, 'success')),
            failed=_dec_int(_get(data, 'failed')),
            tokens=_dec_int(_get(data, 'tokens')),
            unique_issues=_dec_int(_get(data, 'uniqueIssues')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
            name=_dec_string(_get(data, 'name')),
            business_domain_id=_dec_string(_get(data, 'businessDomainId')),
            delivery_metrics=_dec_struct(BusinessDeliveryMetrics, _get(data, 'deliveryMetrics')),
        )
        return obj


@dataclass
class BusinessDomainReport:
    attribution: str = ""
    generated_at: dt.datetime | None = None
    from_: dt.datetime | None = None
    to: dt.datetime | None = None
    summary: AnalyticsSummary = field(default_factory=AnalyticsSummary)
    delivery: AnalyticsDeliverySummary = field(default_factory=AnalyticsDeliverySummary)
    trend: list[AnalyticsTrendPoint] = field(default_factory=list)
    projects: list[BusinessDomainProjectUsage] = field(default_factory=list)
    business_domains: list[BusinessDomainUsage] = field(default_factory=list)
    delivery_metrics: BusinessDeliveryMetrics = field(default_factory=BusinessDeliveryMetrics)
    delivery_trend: list[BusinessDeliveryTrendPoint] = field(default_factory=list)
    time_zone: str = ""
    grain: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['attribution'] = self.attribution
        out['generatedAt'] = _wire_time(self.generated_at)
        out['from'] = _wire_time(self.from_)
        out['to'] = _wire_time(self.to)
        out['summary'] = _wire_struct(self.summary)
        out['delivery'] = _wire_struct(self.delivery)
        out['trend'] = _wire_struct_list(self.trend)
        out['projects'] = _wire_struct_list(self.projects)
        out['businessDomains'] = _wire_struct_list(self.business_domains)
        out['deliveryMetrics'] = _wire_struct(self.delivery_metrics)
        out['deliveryTrend'] = _wire_struct_list(self.delivery_trend)
        out['timeZone'] = self.time_zone
        out['grain'] = self.grain
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDomainReport:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDomainReport")
        obj = cls(
            attribution=_dec_string(_get(data, 'attribution')),
            generated_at=_parse_time(_get(data, 'generatedAt')),
            from_=_parse_time(_get(data, 'from')),
            to=_parse_time(_get(data, 'to')),
            summary=_dec_struct(AnalyticsSummary, _get(data, 'summary')),
            delivery=_dec_struct(AnalyticsDeliverySummary, _get(data, 'delivery')),
            trend=[_dec_struct(AnalyticsTrendPoint, x) for x in _dec_list(_get(data, 'trend'))],
            projects=[_dec_struct(BusinessDomainProjectUsage, x) for x in _dec_list(_get(data, 'projects'))],
            business_domains=[_dec_struct(BusinessDomainUsage, x) for x in _dec_list(_get(data, 'businessDomains'))],
            delivery_metrics=_dec_struct(BusinessDeliveryMetrics, _get(data, 'deliveryMetrics')),
            delivery_trend=[_dec_struct(BusinessDeliveryTrendPoint, x) for x in _dec_list(_get(data, 'deliveryTrend'))],
            time_zone=_dec_string(_get(data, 'timeZone')),
            grain=_dec_string(_get(data, 'grain')),
        )
        return obj


@dataclass
class BusinessDomainUsage:
    id: str = ""
    name: str = ""
    active: bool = False
    project_count: int = 0
    runs: int = 0
    success: int = 0
    failed: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_cny: float = 0
    cost_known: bool = False
    unique_issues: int = 0
    delivered: int = 0
    delivery_metrics: BusinessDeliveryMetrics = field(default_factory=BusinessDeliveryMetrics)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['active'] = self.active
        out['projectCount'] = self.project_count
        out['runs'] = self.runs
        out['success'] = self.success
        out['failed'] = self.failed
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costCny'] = self.cost_cny
        out['costKnown'] = self.cost_known
        out['uniqueIssues'] = self.unique_issues
        out['delivered'] = self.delivered
        out['deliveryMetrics'] = _wire_struct(self.delivery_metrics)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> BusinessDomainUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type BusinessDomainUsage")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            active=_dec_bool(_get(data, 'active')),
            project_count=_dec_int(_get(data, 'projectCount')),
            runs=_dec_int(_get(data, 'runs')),
            success=_dec_int(_get(data, 'success')),
            failed=_dec_int(_get(data, 'failed')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_cny=_dec_float(_get(data, 'costCny')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
            unique_issues=_dec_int(_get(data, 'uniqueIssues')),
            delivered=_dec_int(_get(data, 'delivered')),
            delivery_metrics=_dec_struct(BusinessDeliveryMetrics, _get(data, 'deliveryMetrics')),
        )
        return obj


@dataclass
class CLIModel:
    id: str = ""
    name: str = ""
    context_window: int = 0
    efforts: dict[str, str] = field(default_factory=dict)
    default_effort: str = ""
    reasoning_efforts: list[str] | None = None
    discovered_reasoning_efforts: list[str] | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.name != "": out['name'] = self.name
        if self.context_window != 0: out['contextWindow'] = self.context_window
        if self.efforts: out['efforts'] = (dict(self.efforts) if self.efforts is not None else None)
        if self.default_effort != "": out['defaultEffort'] = self.default_effort
        if self.reasoning_efforts is not None: out['reasoningEfforts'] = (list(self.reasoning_efforts) if self.reasoning_efforts is not None else None)
        if self.discovered_reasoning_efforts is not None: out['discoveredReasoningEfforts'] = (list(self.discovered_reasoning_efforts) if self.discovered_reasoning_efforts is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> CLIModel:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type CLIModel")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            context_window=_dec_int(_get(data, 'contextWindow')),
            efforts=_dec_str_map(_get(data, 'efforts')),
            default_effort=_dec_string(_get(data, 'defaultEffort')),
            reasoning_efforts=_dec_opt_str_list(_get(data, 'reasoningEfforts')),
            discovered_reasoning_efforts=_dec_opt_str_list(_get(data, 'discoveredReasoningEfforts')),
        )
        return obj


@dataclass
class ChatMember:
    user_id: int = 0
    name: str = ""
    role: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['userId'] = self.user_id
        out['name'] = self.name
        if self.role != "": out['role'] = self.role
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ChatMember:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ChatMember")
        obj = cls(
            user_id=_dec_int(_get(data, 'userId')),
            name=_dec_string(_get(data, 'name')),
            role=_dec_string(_get(data, 'role')),
        )
        return obj


@dataclass
class ChatMessage:
    id: str = ""
    room_id: str = ""
    user_id: int = 0
    author: str = ""
    kind: str = ""
    body: str = ""
    issue_id: str = ""
    issue_number: int = 0
    issue_title: str = ""
    target_type: str = ""
    target_id: str = ""
    target_name: str = ""
    workflow_id: str = ""
    agent_id: str = ""
    task_id: str = ""
    run_id: str = ""
    dispatch_error: str = ""
    workflow_name: str = ""
    lane: int = 0
    run_final: str = ""
    node_id: str = ""
    node_name: str = ""
    node_status: str = ""
    attempt: int = 0
    run_status: str = ""
    run_total: int = 0
    run_completed: int = 0
    run_current: list[str] = field(default_factory=list)
    resolved: bool = False
    thread_id: str = ""
    to_ai: bool = False
    ai_status: str = ""
    ai_error: str = ""
    ai_session_id: str = ""
    ai_requester_id: int = 0
    ai_progress: str = ""
    artifact_id: str = ""
    artifact_version: int = 0
    attachments: list[AssistantAttachment] = field(default_factory=list)
    can_reject: bool = False
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['roomId'] = self.room_id
        if self.user_id != 0: out['userId'] = self.user_id
        if self.author != "": out['author'] = self.author
        out['kind'] = self.kind
        out['body'] = self.body
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.issue_number != 0: out['issueNumber'] = self.issue_number
        if self.issue_title != "": out['issueTitle'] = self.issue_title
        if self.target_type != "": out['targetType'] = self.target_type
        if self.target_id != "": out['targetId'] = self.target_id
        if self.target_name != "": out['targetName'] = self.target_name
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.agent_id != "": out['agentId'] = self.agent_id
        if self.task_id != "": out['taskId'] = self.task_id
        if self.run_id != "": out['runId'] = self.run_id
        if self.dispatch_error != "": out['dispatchError'] = self.dispatch_error
        if self.workflow_name != "": out['workflowName'] = self.workflow_name
        if self.lane != 0: out['lane'] = self.lane
        if self.run_final != "": out['runFinal'] = self.run_final
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.node_name != "": out['nodeName'] = self.node_name
        if self.node_status != "": out['nodeStatus'] = self.node_status
        if self.attempt != 0: out['attempt'] = self.attempt
        if self.run_status != "": out['runStatus'] = self.run_status
        if self.run_total != 0: out['runTotal'] = self.run_total
        if self.run_completed != 0: out['runCompleted'] = self.run_completed
        if self.run_current: out['runCurrent'] = list(self.run_current)
        if self.resolved: out['resolved'] = self.resolved
        if self.thread_id != "": out['threadId'] = self.thread_id
        if self.to_ai: out['toAi'] = self.to_ai
        if self.ai_status != "": out['aiStatus'] = self.ai_status
        if self.ai_error != "": out['aiError'] = self.ai_error
        if self.ai_session_id != "": out['aiSessionId'] = self.ai_session_id
        if self.ai_requester_id != 0: out['aiRequesterId'] = self.ai_requester_id
        if self.ai_progress != "": out['aiProgress'] = self.ai_progress
        if self.artifact_id != "": out['artifactId'] = self.artifact_id
        if self.artifact_version != 0: out['artifactVersion'] = self.artifact_version
        if self.attachments: out['attachments'] = _wire_struct_list(self.attachments)
        if self.can_reject: out['canReject'] = self.can_reject
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ChatMessage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ChatMessage")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            room_id=_dec_string(_get(data, 'roomId')),
            user_id=_dec_int(_get(data, 'userId')),
            author=_dec_string(_get(data, 'author')),
            kind=_dec_string(_get(data, 'kind')),
            body=_dec_string(_get(data, 'body')),
            issue_id=_dec_string(_get(data, 'issueId')),
            issue_number=_dec_int(_get(data, 'issueNumber')),
            issue_title=_dec_string(_get(data, 'issueTitle')),
            target_type=_dec_string(_get(data, 'targetType')),
            target_id=_dec_string(_get(data, 'targetId')),
            target_name=_dec_string(_get(data, 'targetName')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            agent_id=_dec_string(_get(data, 'agentId')),
            task_id=_dec_string(_get(data, 'taskId')),
            run_id=_dec_string(_get(data, 'runId')),
            dispatch_error=_dec_string(_get(data, 'dispatchError')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            lane=_dec_int(_get(data, 'lane')),
            run_final=_dec_string(_get(data, 'runFinal')),
            node_id=_dec_string(_get(data, 'nodeId')),
            node_name=_dec_string(_get(data, 'nodeName')),
            node_status=_dec_string(_get(data, 'nodeStatus')),
            attempt=_dec_int(_get(data, 'attempt')),
            run_status=_dec_string(_get(data, 'runStatus')),
            run_total=_dec_int(_get(data, 'runTotal')),
            run_completed=_dec_int(_get(data, 'runCompleted')),
            run_current=_dec_str_list(_get(data, 'runCurrent')),
            resolved=_dec_bool(_get(data, 'resolved')),
            thread_id=_dec_string(_get(data, 'threadId')),
            to_ai=_dec_bool(_get(data, 'toAi')),
            ai_status=_dec_string(_get(data, 'aiStatus')),
            ai_error=_dec_string(_get(data, 'aiError')),
            ai_session_id=_dec_string(_get(data, 'aiSessionId')),
            ai_requester_id=_dec_int(_get(data, 'aiRequesterId')),
            ai_progress=_dec_string(_get(data, 'aiProgress')),
            artifact_id=_dec_string(_get(data, 'artifactId')),
            artifact_version=_dec_int(_get(data, 'artifactVersion')),
            attachments=[_dec_struct(AssistantAttachment, x) for x in _dec_list(_get(data, 'attachments'))],
            can_reject=_dec_bool(_get(data, 'canReject')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class ChatRoom:
    id: str = ""
    project_id: str = ""
    name: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['name'] = self.name
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ChatRoom:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ChatRoom")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            name=_dec_string(_get(data, 'name')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class ChatRoomView:
    id: str = ""
    project_id: str = ""
    name: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    members: list[ChatMember] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['name'] = self.name
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.members: out['members'] = _wire_struct_list(self.members)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ChatRoomView:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ChatRoomView")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            name=_dec_string(_get(data, 'name')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            members=[_dec_struct(ChatMember, x) for x in _dec_list(_get(data, 'members'))],
        )
        return obj


@dataclass
class ClarificationAssessment:
    summary: str = ""
    status: str = ""
    language: str = ""
    history: list[ClarificationMessage] = field(default_factory=list)
    questions: list[ClarificationQuestion] = field(default_factory=list)
    session_id: str = ""
    session_user_id: int = 0
    write_back_status: str = ""
    write_back_error: str = ""
    write_back_fingerprint: str = ""
    write_back_at: dt.datetime | None = None
    started_at: dt.datetime | None = None
    gated: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.summary != "": out['summary'] = self.summary
        if self.status != "": out['status'] = self.status
        if self.language != "": out['language'] = self.language
        if self.history: out['history'] = _wire_struct_list(self.history)
        if self.questions: out['questions'] = _wire_struct_list(self.questions)
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.session_user_id != 0: out['sessionUserId'] = self.session_user_id
        if self.write_back_status != "": out['writeBackStatus'] = self.write_back_status
        if self.write_back_error != "": out['writeBackError'] = self.write_back_error
        if self.write_back_fingerprint != "": out['writeBackFingerprint'] = self.write_back_fingerprint
        out['writeBackAt'] = _wire_time(self.write_back_at)
        out['startedAt'] = _wire_time(self.started_at)
        if self.gated: out['gated'] = self.gated
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ClarificationAssessment:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ClarificationAssessment")
        obj = cls(
            summary=_dec_string(_get(data, 'summary')),
            status=_dec_string(_get(data, 'status')),
            language=_dec_string(_get(data, 'language')),
            history=[_dec_struct(ClarificationMessage, x) for x in _dec_list(_get(data, 'history'))],
            questions=[_dec_struct(ClarificationQuestion, x) for x in _dec_list(_get(data, 'questions'))],
            session_id=_dec_string(_get(data, 'sessionId')),
            session_user_id=_dec_int(_get(data, 'sessionUserId')),
            write_back_status=_dec_string(_get(data, 'writeBackStatus')),
            write_back_error=_dec_string(_get(data, 'writeBackError')),
            write_back_fingerprint=_dec_string(_get(data, 'writeBackFingerprint')),
            write_back_at=_parse_time(_get(data, 'writeBackAt')),
            started_at=_parse_time(_get(data, 'startedAt')),
            gated=_dec_bool(_get(data, 'gated')),
        )
        return obj


@dataclass
class ClarificationInput:
    status: str = ""
    revision: str = ""
    source: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['status'] = self.status
        if self.revision != "": out['revision'] = self.revision
        if self.source != "": out['source'] = self.source
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ClarificationInput:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ClarificationInput")
        obj = cls(
            status=_dec_string(_get(data, 'status')),
            revision=_dec_string(_get(data, 'revision')),
            source=_dec_string(_get(data, 'source')),
        )
        return obj


@dataclass
class ClarificationMessage:
    role: str = ""
    content: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['role'] = self.role
        out['content'] = self.content
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ClarificationMessage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ClarificationMessage")
        obj = cls(
            role=_dec_string(_get(data, 'role')),
            content=_dec_string(_get(data, 'content')),
        )
        return obj


@dataclass
class ClarificationQuestion:
    id: str = ""
    question: str = ""
    options: list[str] = field(default_factory=list)
    multi_select: bool = False
    free_text: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['question'] = self.question
        if self.options: out['options'] = list(self.options)
        if self.multi_select: out['multiSelect'] = self.multi_select
        if self.free_text: out['freeText'] = self.free_text
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ClarificationQuestion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ClarificationQuestion")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            question=_dec_string(_get(data, 'question')),
            options=_dec_str_list(_get(data, 'options')),
            multi_select=_dec_bool(_get(data, 'multiSelect')),
            free_text=_dec_bool(_get(data, 'freeText')),
        )
        return obj


@dataclass
class ConflictBlock:
    file: str = ""
    ours: str = ""
    theirs: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['file'] = self.file
        if self.ours != "": out['ours'] = self.ours
        if self.theirs != "": out['theirs'] = self.theirs
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConflictBlock:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ConflictBlock")
        obj = cls(
            file=_dec_string(_get(data, 'file')),
            ours=_dec_string(_get(data, 'ours')),
            theirs=_dec_string(_get(data, 'theirs')),
        )
        return obj


@dataclass
class ConnectorFieldSpec:
    key: str = ""
    label: str = ""
    kind: str = ""
    placeholder: str = ""
    required: bool = False
    help: str = ""
    secret: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['key'] = self.key
        out['label'] = self.label
        out['kind'] = self.kind
        if self.placeholder != "": out['placeholder'] = self.placeholder
        if self.required: out['required'] = self.required
        if self.help != "": out['help'] = self.help
        if self.secret: out['secret'] = self.secret
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConnectorFieldSpec:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ConnectorFieldSpec")
        obj = cls(
            key=_dec_string(_get(data, 'key')),
            label=_dec_string(_get(data, 'label')),
            kind=_dec_string(_get(data, 'kind')),
            placeholder=_dec_string(_get(data, 'placeholder')),
            required=_dec_bool(_get(data, 'required')),
            help=_dec_string(_get(data, 'help')),
            secret=_dec_bool(_get(data, 'secret')),
        )
        return obj


@dataclass
class ConnectorTypeMeta:
    type: str = ""
    name: str = ""
    description: str = ""
    supports_sub_sources: bool = False
    default_auth_type: str = ""
    fields: list[ConnectorFieldSpec] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['type'] = self.type
        out['name'] = self.name
        out['description'] = self.description
        out['supportsSubSources'] = self.supports_sub_sources
        if self.default_auth_type != "": out['defaultAuthType'] = self.default_auth_type
        out['fields'] = _wire_struct_list(self.fields)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ConnectorTypeMeta:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ConnectorTypeMeta")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            name=_dec_string(_get(data, 'name')),
            description=_dec_string(_get(data, 'description')),
            supports_sub_sources=_dec_bool(_get(data, 'supportsSubSources')),
            default_auth_type=_dec_string(_get(data, 'defaultAuthType')),
            fields=[_dec_struct(ConnectorFieldSpec, x) for x in _dec_list(_get(data, 'fields'))],
        )
        return obj


@dataclass
class DefinitionRevision:
    id: str = ""
    kind: str = ""
    entity_id: str = ""
    version: int = 0
    revision: int = 0
    name: str = ""
    summary: str = ""
    payload: Any = None
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['kind'] = self.kind
        out['entityId'] = self.entity_id
        out['version'] = self.version
        out['revision'] = self.revision
        out['name'] = self.name
        if self.summary != "": out['summary'] = self.summary
        out['payload'] = _wire_raw(self.payload)
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> DefinitionRevision:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type DefinitionRevision")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            kind=_dec_string(_get(data, 'kind')),
            entity_id=_dec_string(_get(data, 'entityId')),
            version=_dec_int(_get(data, 'version')),
            revision=_dec_int(_get(data, 'revision')),
            name=_dec_string(_get(data, 'name')),
            summary=_dec_string(_get(data, 'summary')),
            payload=_copy_raw(_get(data, 'payload')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class DeliveryMR:
    repository_id: str = ""
    repository: str = ""
    project: str = ""
    iid: int = 0
    url: str = ""
    state: str = ""
    target_branch: str = ""
    gongfeng_state: str = ""
    head_sha: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.repository_id != "": out['repositoryId'] = self.repository_id
        if self.repository != "": out['repository'] = self.repository
        if self.project != "": out['project'] = self.project
        if self.iid != 0: out['iid'] = self.iid
        out['url'] = self.url
        if self.state != "": out['state'] = self.state
        if self.target_branch != "": out['targetBranch'] = self.target_branch
        return out

    @classmethod
    def from_wire(cls, data: Any) -> DeliveryMR:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type DeliveryMR")
        obj = cls(
            repository_id=_dec_string(_get(data, 'repositoryId')),
            repository=_dec_string(_get(data, 'repository')),
            project=_dec_string(_get(data, 'project')),
            iid=_dec_int(_get(data, 'iid')),
            url=_dec_string(_get(data, 'url')),
            state=_dec_string(_get(data, 'state')),
            target_branch=_dec_string(_get(data, 'targetBranch')),
        )
        return obj


@dataclass
class DockerfileDefinition:
    id: str = ""
    name: str = ""
    project_id: str = ""
    shared: bool = False
    description: str = ""
    content: str = ""
    files: dict[str, str] = field(default_factory=dict)
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        out['description'] = self.description
        out['content'] = self.content
        if self.files: out['files'] = (dict(self.files) if self.files is not None else None)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> DockerfileDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type DockerfileDefinition")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            description=_dec_string(_get(data, 'description')),
            content=_dec_string(_get(data, 'content')),
            files=_dec_str_map(_get(data, 'files')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class ErrorObservation:
    code: str = ""
    type: str = ""
    message: str = ""
    retryable: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.code != "": out['code'] = self.code
        if self.type != "": out['type'] = self.type
        out['message'] = self.message
        out['retryable'] = self.retryable
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ErrorObservation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ErrorObservation")
        obj = cls(
            code=_dec_string(_get(data, 'code')),
            type=_dec_string(_get(data, 'type')),
            message=_dec_string(_get(data, 'message')),
            retryable=_dec_bool(_get(data, 'retryable')),
        )
        return obj


@dataclass
class EvoArmStats:
    runs: int = 0
    clean: int = 0
    reworked: int = 0
    failed: int = 0
    rate: float = 0
    avg_tokens: int = 0
    avg_tools: float = 0
    avg_duration: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runs'] = self.runs
        out['clean'] = self.clean
        out['reworked'] = self.reworked
        out['failed'] = self.failed
        out['rate'] = self.rate
        if self.avg_tokens != 0: out['avgTokens'] = self.avg_tokens
        if self.avg_tools != 0: out['avgTools'] = self.avg_tools
        if self.avg_duration != 0: out['avgDuration'] = self.avg_duration
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoArmStats:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoArmStats")
        obj = cls(
            runs=_dec_int(_get(data, 'runs')),
            clean=_dec_int(_get(data, 'clean')),
            reworked=_dec_int(_get(data, 'reworked')),
            failed=_dec_int(_get(data, 'failed')),
            rate=_dec_float(_get(data, 'rate')),
            avg_tokens=_dec_int(_get(data, 'avgTokens')),
            avg_tools=_dec_float(_get(data, 'avgTools')),
            avg_duration=_dec_float(_get(data, 'avgDuration')),
        )
        return obj


@dataclass
class EvoSOPAssertion:
    id: str = ""
    name: str = ""
    kind: str = ""
    target_scope: str = ""
    enabled: bool = False
    path: str = ""
    required_fields: list[str] = field(default_factory=list)
    field_path: str = ""
    allowed_values: list[str] = field(default_factory=list)
    expected_value: str = ""
    regex: str = ""
    contains: list[str] = field(default_factory=list)
    sample_run_id: str = ""
    prompt: str = ""
    expression: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['kind'] = self.kind
        if self.target_scope != "": out['targetScope'] = self.target_scope
        out['enabled'] = self.enabled
        if self.path != "": out['path'] = self.path
        if self.required_fields: out['requiredFields'] = list(self.required_fields)
        if self.field_path != "": out['fieldPath'] = self.field_path
        if self.allowed_values: out['allowedValues'] = list(self.allowed_values)
        if self.expected_value != "": out['expectedValue'] = self.expected_value
        if self.regex != "": out['regex'] = self.regex
        if self.contains: out['contains'] = list(self.contains)
        if self.sample_run_id != "": out['sampleRunId'] = self.sample_run_id
        if self.prompt != "": out['prompt'] = self.prompt
        if self.expression != "": out['expression'] = self.expression
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPAssertion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPAssertion")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            kind=_dec_string(_get(data, 'kind')),
            target_scope=_dec_string(_get(data, 'targetScope')),
            enabled=_dec_bool(_get(data, 'enabled')),
            path=_dec_string(_get(data, 'path')),
            required_fields=_dec_str_list(_get(data, 'requiredFields')),
            field_path=_dec_string(_get(data, 'fieldPath')),
            allowed_values=_dec_str_list(_get(data, 'allowedValues')),
            expected_value=_dec_string(_get(data, 'expectedValue')),
            regex=_dec_string(_get(data, 'regex')),
            contains=_dec_str_list(_get(data, 'contains')),
            sample_run_id=_dec_string(_get(data, 'sampleRunId')),
            prompt=_dec_string(_get(data, 'prompt')),
            expression=_dec_string(_get(data, 'expression')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class EvoAssertionBacktest:
    assertion: EvoSOPAssertion = field(default_factory=EvoSOPAssertion)
    expression: str = ""
    tested_runs: int = 0
    passed_runs: int = 0
    all_passed: bool = False
    details: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['assertion'] = _wire_struct(self.assertion)
        out['expression'] = self.expression
        out['testedRuns'] = self.tested_runs
        out['passedRuns'] = self.passed_runs
        out['allPassed'] = self.all_passed
        if self.details: out['details'] = list(self.details)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoAssertionBacktest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoAssertionBacktest")
        obj = cls(
            assertion=_dec_struct(EvoSOPAssertion, _get(data, 'assertion')),
            expression=_dec_string(_get(data, 'expression')),
            tested_runs=_dec_int(_get(data, 'testedRuns')),
            passed_runs=_dec_int(_get(data, 'passedRuns')),
            all_passed=_dec_bool(_get(data, 'allPassed')),
            details=_dec_str_list(_get(data, 'details')),
        )
        return obj


@dataclass
class EvoAssertionResult:
    assertion_id: str = ""
    name: str = ""
    kind: str = ""
    passed: bool = False
    detail: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['assertionId'] = self.assertion_id
        out['name'] = self.name
        out['kind'] = self.kind
        out['passed'] = self.passed
        if self.detail != "": out['detail'] = self.detail
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoAssertionResult:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoAssertionResult")
        obj = cls(
            assertion_id=_dec_string(_get(data, 'assertionId')),
            name=_dec_string(_get(data, 'name')),
            kind=_dec_string(_get(data, 'kind')),
            passed=_dec_bool(_get(data, 'passed')),
            detail=_dec_string(_get(data, 'detail')),
        )
        return obj


@dataclass
class EvoAssetHealth:
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    runs: int = 0
    succeeded: int = 0
    failed: int = 0
    reworked: int = 0
    success_rate: float = 0
    level: int = 0
    latest_version: int = 0
    open_findings: int = 0
    read_only_reason: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        out['assetName'] = self.asset_name
        out['runs'] = self.runs
        out['succeeded'] = self.succeeded
        out['failed'] = self.failed
        out['reworked'] = self.reworked
        out['successRate'] = self.success_rate
        out['level'] = self.level
        if self.latest_version != 0: out['latestVersion'] = self.latest_version
        if self.open_findings != 0: out['openFindings'] = self.open_findings
        if self.read_only_reason != "": out['readOnlyReason'] = self.read_only_reason
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoAssetHealth:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoAssetHealth")
        obj = cls(
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            runs=_dec_int(_get(data, 'runs')),
            succeeded=_dec_int(_get(data, 'succeeded')),
            failed=_dec_int(_get(data, 'failed')),
            reworked=_dec_int(_get(data, 'reworked')),
            success_rate=_dec_float(_get(data, 'successRate')),
            level=_dec_int(_get(data, 'level')),
            latest_version=_dec_int(_get(data, 'latestVersion')),
            open_findings=_dec_int(_get(data, 'openFindings')),
            read_only_reason=_dec_string(_get(data, 'readOnlyReason')),
        )
        return obj


@dataclass
class EvoAssetOverride:
    agent_prompts: dict[str, str] = field(default_factory=dict)
    rule_contents: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.agent_prompts: out['agentPrompts'] = (dict(self.agent_prompts) if self.agent_prompts is not None else None)
        if self.rule_contents: out['ruleContents'] = (dict(self.rule_contents) if self.rule_contents is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoAssetOverride:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoAssetOverride")
        obj = cls(
            agent_prompts=_dec_str_map(_get(data, 'agentPrompts')),
            rule_contents=_dec_str_map(_get(data, 'ruleContents')),
        )
        return obj


@dataclass
class EvoAssetRef:
    kind: str = ""
    id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['kind'] = self.kind
        out['id'] = self.id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoAssetRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoAssetRef")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            id=_dec_string(_get(data, 'id')),
        )
        return obj


@dataclass
class EvoBudgetConfig:
    daily_token_limit: int = 0
    monthly_token_limit: int = 0
    updated_by: int = 0
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.daily_token_limit != 0: out['dailyTokenLimit'] = self.daily_token_limit
        if self.monthly_token_limit != 0: out['monthlyTokenLimit'] = self.monthly_token_limit
        if self.updated_by != 0: out['updatedBy'] = self.updated_by
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoBudgetConfig:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoBudgetConfig")
        obj = cls(
            daily_token_limit=_dec_int(_get(data, 'dailyTokenLimit')),
            monthly_token_limit=_dec_int(_get(data, 'monthlyTokenLimit')),
            updated_by=_dec_int(_get(data, 'updatedBy')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class EvoBudgetStatus:
    daily_token_limit: int = 0
    monthly_token_limit: int = 0
    daily_used_tokens: int = 0
    monthly_used_tokens: int = 0
    daily_exceeded: bool = False
    monthly_exceeded: bool = False
    exceeded: bool = False
    reason: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['dailyTokenLimit'] = self.daily_token_limit
        out['monthlyTokenLimit'] = self.monthly_token_limit
        out['dailyUsedTokens'] = self.daily_used_tokens
        out['monthlyUsedTokens'] = self.monthly_used_tokens
        if self.daily_exceeded: out['dailyExceeded'] = self.daily_exceeded
        if self.monthly_exceeded: out['monthlyExceeded'] = self.monthly_exceeded
        if self.exceeded: out['exceeded'] = self.exceeded
        if self.reason != "": out['reason'] = self.reason
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoBudgetStatus:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoBudgetStatus")
        obj = cls(
            daily_token_limit=_dec_int(_get(data, 'dailyTokenLimit')),
            monthly_token_limit=_dec_int(_get(data, 'monthlyTokenLimit')),
            daily_used_tokens=_dec_int(_get(data, 'dailyUsedTokens')),
            monthly_used_tokens=_dec_int(_get(data, 'monthlyUsedTokens')),
            daily_exceeded=_dec_bool(_get(data, 'dailyExceeded')),
            monthly_exceeded=_dec_bool(_get(data, 'monthlyExceeded')),
            exceeded=_dec_bool(_get(data, 'exceeded')),
            reason=_dec_string(_get(data, 'reason')),
        )
        return obj


@dataclass
class EvoCanary:
    percent: int = 0
    min_runs: int = 0
    status: str = ""
    auto: bool = False
    started_by: int = 0
    started_at: dt.datetime | None = None
    checked_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    canary: EvoArmStats = field(default_factory=EvoArmStats)
    control: EvoArmStats = field(default_factory=EvoArmStats)
    prob_worse: float = 0
    verdict: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['percent'] = self.percent
        out['minRuns'] = self.min_runs
        out['status'] = self.status
        if self.auto: out['auto'] = self.auto
        if self.started_by != 0: out['startedBy'] = self.started_by
        out['startedAt'] = _wire_time(self.started_at)
        out['checkedAt'] = _wire_time(self.checked_at)
        out['endedAt'] = _wire_time(self.ended_at)
        out['canary'] = _wire_struct(self.canary)
        out['control'] = _wire_struct(self.control)
        out['probWorse'] = self.prob_worse
        if self.verdict != "": out['verdict'] = self.verdict
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoCanary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoCanary")
        obj = cls(
            percent=_dec_int(_get(data, 'percent')),
            min_runs=_dec_int(_get(data, 'minRuns')),
            status=_dec_string(_get(data, 'status')),
            auto=_dec_bool(_get(data, 'auto')),
            started_by=_dec_int(_get(data, 'startedBy')),
            started_at=_parse_time(_get(data, 'startedAt')),
            checked_at=_parse_time(_get(data, 'checkedAt')),
            ended_at=_parse_time(_get(data, 'endedAt')),
            canary=_dec_struct(EvoArmStats, _get(data, 'canary')),
            control=_dec_struct(EvoArmStats, _get(data, 'control')),
            prob_worse=_dec_float(_get(data, 'probWorse')),
            verdict=_dec_string(_get(data, 'verdict')),
        )
        return obj


@dataclass
class EvoChangePoint:
    title: str = ""
    reason: str = ""
    before: str = ""
    after: str = ""
    source_run_ids: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['title'] = self.title
        if self.reason != "": out['reason'] = self.reason
        out['before'] = self.before
        out['after'] = self.after
        if self.source_run_ids: out['sourceRunIds'] = list(self.source_run_ids)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoChangePoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoChangePoint")
        obj = cls(
            title=_dec_string(_get(data, 'title')),
            reason=_dec_string(_get(data, 'reason')),
            before=_dec_string(_get(data, 'before')),
            after=_dec_string(_get(data, 'after')),
            source_run_ids=_dec_str_list(_get(data, 'sourceRunIds')),
        )
        return obj


@dataclass
class EvoChangeReview:
    problem: str = ""
    reason: str = ""
    changes: list[EvoChangePoint] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['problem'] = self.problem
        out['reason'] = self.reason
        if self.changes: out['changes'] = _wire_struct_list(self.changes)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoChangeReview:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoChangeReview")
        obj = cls(
            problem=_dec_string(_get(data, 'problem')),
            reason=_dec_string(_get(data, 'reason')),
            changes=[_dec_struct(EvoChangePoint, x) for x in _dec_list(_get(data, 'changes'))],
        )
        return obj


@dataclass
class EvoClusterOccurrence:
    run_id: str = ""
    detail: str = ""
    count: int = 0
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runId'] = self.run_id
        out['detail'] = self.detail
        out['count'] = self.count
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoClusterOccurrence:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoClusterOccurrence")
        obj = cls(
            run_id=_dec_string(_get(data, 'runId')),
            detail=_dec_string(_get(data, 'detail')),
            count=_dec_int(_get(data, 'count')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class EvoFinding:
    id: str = ""
    project_id: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    workflow_ids: list[str] = field(default_factory=list)
    title: str = ""
    summary: str = ""
    severity: str = ""
    signals: list[EvoSignal] = field(default_factory=list)
    sample_run_ids: list[str] = field(default_factory=list)
    status: str = ""
    proposal_id: str = ""
    triage: EvoTriage | None = None
    clusters: list[EvoSignalCluster] = field(default_factory=list)
    trend: list[float] = field(default_factory=list)
    first_seen_at: dt.datetime | None = None
    last_seen_at: dt.datetime | None = None
    snoozed_until: dt.datetime | None = None
    close_note: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        if self.asset_name != "": out['assetName'] = self.asset_name
        if self.workflow_ids: out['workflowIds'] = list(self.workflow_ids)
        out['title'] = self.title
        if self.summary != "": out['summary'] = self.summary
        out['severity'] = self.severity
        if self.signals: out['signals'] = _wire_struct_list(self.signals)
        if self.sample_run_ids: out['sampleRunIds'] = list(self.sample_run_ids)
        out['status'] = self.status
        if self.proposal_id != "": out['proposalId'] = self.proposal_id
        if self.triage is not None: out['triage'] = (self.triage.to_wire() if self.triage is not None else None)
        if self.clusters: out['clusters'] = _wire_struct_list(self.clusters)
        if self.trend: out['trend'] = list(self.trend)
        out['firstSeenAt'] = _wire_time(self.first_seen_at)
        out['lastSeenAt'] = _wire_time(self.last_seen_at)
        out['snoozedUntil'] = _wire_time(self.snoozed_until)
        if self.close_note != "": out['closeNote'] = self.close_note
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoFinding:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoFinding")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            workflow_ids=_dec_str_list(_get(data, 'workflowIds')),
            title=_dec_string(_get(data, 'title')),
            summary=_dec_string(_get(data, 'summary')),
            severity=_dec_string(_get(data, 'severity')),
            signals=[_dec_struct(EvoSignal, x) for x in _dec_list(_get(data, 'signals'))],
            sample_run_ids=_dec_str_list(_get(data, 'sampleRunIds')),
            status=_dec_string(_get(data, 'status')),
            proposal_id=_dec_string(_get(data, 'proposalId')),
            triage=_dec_opt_struct(EvoTriage, _get(data, 'triage')),
            clusters=[_dec_struct(EvoSignalCluster, x) for x in _dec_list(_get(data, 'clusters'))],
            trend=_dec_float_list(_get(data, 'trend')),
            first_seen_at=_parse_time(_get(data, 'firstSeenAt')),
            last_seen_at=_parse_time(_get(data, 'lastSeenAt')),
            snoozed_until=_parse_time(_get(data, 'snoozedUntil')),
            close_note=_dec_string(_get(data, 'closeNote')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class EvoSOPDetectionSetting:
    enabled: bool = False
    model: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['enabled'] = self.enabled
        if self.model != "": out['model'] = self.model
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPDetectionSetting:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPDetectionSetting")
        obj = cls(
            enabled=_dec_bool(_get(data, 'enabled')),
            model=_dec_string(_get(data, 'model')),
        )
        return obj


@dataclass
class EvoOverview:
    sop_detection: EvoSOPDetectionSetting = field(default_factory=EvoSOPDetectionSetting)
    budget: EvoBudgetStatus = field(default_factory=EvoBudgetStatus)
    project_id: str = ""
    findings: list[EvoFinding] = field(default_factory=list)
    validating: list[EvoProposal] = field(default_factory=list)
    pending: list[EvoProposal] = field(default_factory=list)
    queue: list[EvoQueueItem] = field(default_factory=list)
    trial: list[EvoProposal] = field(default_factory=list)
    recent: list[EvoProposal] = field(default_factory=list)
    health: list[EvoAssetHealth] = field(default_factory=list)
    policies: list[EvoPolicy] = field(default_factory=list)
    sops: list[EvoSOPSummary] = field(default_factory=list)
    window_days: int = 0
    generated_at: dt.datetime | None = None
    auto_enabled: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sopDetection'] = _wire_struct(self.sop_detection)
        out['budget'] = _wire_struct(self.budget)
        out['projectId'] = self.project_id
        out['findings'] = _wire_struct_list(self.findings)
        out['validating'] = _wire_struct_list(self.validating)
        out['pending'] = _wire_struct_list(self.pending)
        out['queue'] = _wire_struct_list(self.queue)
        out['trial'] = _wire_struct_list(self.trial)
        out['recent'] = _wire_struct_list(self.recent)
        out['health'] = _wire_struct_list(self.health)
        out['policies'] = _wire_struct_list(self.policies)
        out['sops'] = _wire_struct_list(self.sops)
        out['windowDays'] = self.window_days
        out['generatedAt'] = _wire_time(self.generated_at)
        out['autoEnabled'] = self.auto_enabled
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoOverview:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoOverview")
        obj = cls(
            sop_detection=_dec_struct(EvoSOPDetectionSetting, _get(data, 'sopDetection')),
            budget=_dec_struct(EvoBudgetStatus, _get(data, 'budget')),
            project_id=_dec_string(_get(data, 'projectId')),
            findings=[_dec_struct(EvoFinding, x) for x in _dec_list(_get(data, 'findings'))],
            validating=[_dec_struct(EvoProposal, x) for x in _dec_list(_get(data, 'validating'))],
            pending=[_dec_struct(EvoProposal, x) for x in _dec_list(_get(data, 'pending'))],
            queue=[_dec_struct(EvoQueueItem, x) for x in _dec_list(_get(data, 'queue'))],
            trial=[_dec_struct(EvoProposal, x) for x in _dec_list(_get(data, 'trial'))],
            recent=[_dec_struct(EvoProposal, x) for x in _dec_list(_get(data, 'recent'))],
            health=[_dec_struct(EvoAssetHealth, x) for x in _dec_list(_get(data, 'health'))],
            policies=[_dec_struct(EvoPolicy, x) for x in _dec_list(_get(data, 'policies'))],
            sops=[_dec_struct(EvoSOPSummary, x) for x in _dec_list(_get(data, 'sops'))],
            window_days=_dec_int(_get(data, 'windowDays')),
            generated_at=_parse_time(_get(data, 'generatedAt')),
            auto_enabled=_dec_bool(_get(data, 'autoEnabled')),
        )
        return obj


@dataclass
class EvoPolicy:
    asset_kind: str = ""
    asset_id: str = ""
    project_id: str = ""
    level: int = 0
    updated_by: int = 0
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        if self.project_id != "": out['projectId'] = self.project_id
        out['level'] = self.level
        if self.updated_by != 0: out['updatedBy'] = self.updated_by
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoPolicy")
        obj = cls(
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            project_id=_dec_string(_get(data, 'projectId')),
            level=_dec_int(_get(data, 'level')),
            updated_by=_dec_int(_get(data, 'updatedBy')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class EvoReplaySummary:
    total: int = 0
    finished: int = 0
    fixed: int = 0
    regressed: int = 0
    unchanged: int = 0
    changed: int = 0
    blocked: int = 0
    assertions_failed: int = 0
    process_before: float = 0
    process_after: float = 0
    process_delta: float = 0
    passed: bool = False
    verdict: str = ""
    goal_metric: str = ""
    goal_before: float = 0
    goal_after: float = 0
    goal_delta_pct: float = 0
    goal_met: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['total'] = self.total
        out['finished'] = self.finished
        out['fixed'] = self.fixed
        out['regressed'] = self.regressed
        out['unchanged'] = self.unchanged
        out['changed'] = self.changed
        out['blocked'] = self.blocked
        if self.assertions_failed != 0: out['assertionsFailed'] = self.assertions_failed
        if self.process_before != 0: out['processBefore'] = self.process_before
        if self.process_after != 0: out['processAfter'] = self.process_after
        if self.process_delta != 0: out['processDelta'] = self.process_delta
        out['passed'] = self.passed
        if self.verdict != "": out['verdict'] = self.verdict
        if self.goal_metric != "": out['goalMetric'] = self.goal_metric
        if self.goal_before != 0: out['goalBefore'] = self.goal_before
        if self.goal_after != 0: out['goalAfter'] = self.goal_after
        if self.goal_delta_pct != 0: out['goalDeltaPct'] = self.goal_delta_pct
        if self.goal_met: out['goalMet'] = self.goal_met
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoReplaySummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoReplaySummary")
        obj = cls(
            total=_dec_int(_get(data, 'total')),
            finished=_dec_int(_get(data, 'finished')),
            fixed=_dec_int(_get(data, 'fixed')),
            regressed=_dec_int(_get(data, 'regressed')),
            unchanged=_dec_int(_get(data, 'unchanged')),
            changed=_dec_int(_get(data, 'changed')),
            blocked=_dec_int(_get(data, 'blocked')),
            assertions_failed=_dec_int(_get(data, 'assertionsFailed')),
            process_before=_dec_float(_get(data, 'processBefore')),
            process_after=_dec_float(_get(data, 'processAfter')),
            process_delta=_dec_float(_get(data, 'processDelta')),
            passed=_dec_bool(_get(data, 'passed')),
            verdict=_dec_string(_get(data, 'verdict')),
            goal_metric=_dec_string(_get(data, 'goalMetric')),
            goal_before=_dec_float(_get(data, 'goalBefore')),
            goal_after=_dec_float(_get(data, 'goalAfter')),
            goal_delta_pct=_dec_float(_get(data, 'goalDeltaPct')),
            goal_met=_dec_bool(_get(data, 'goalMet')),
        )
        return obj


@dataclass
class EvoProposal:
    id: str = ""
    project_id: str = ""
    finding_id: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    workflow_id: str = ""
    language: str = ""
    preferences: list[str] = field(default_factory=list)
    refine_round: int = 0
    refine_history: list[EvoRefineAttempt] = field(default_factory=list)
    title: str = ""
    rationale: str = ""
    review: EvoChangeReview | None = None
    base_content: str = ""
    base_hash: str = ""
    base_version: int = 0
    base_catalog_hash: str = ""
    revision: int = 0
    candidate_content: str = ""
    status: str = ""
    model: str = ""
    replays: list[EvoReplay] = field(default_factory=list)
    expected_replays: int = 0
    summary: EvoReplaySummary = field(default_factory=EvoReplaySummary)
    semantic_judge: EvoSemanticComparison | None = None
    auto_release_blocked: str = ""
    error: str = ""
    created_by: int = 0
    decided_by: int = 0
    decision_note: str = ""
    released_version: int = 0
    canary: EvoCanary | None = None
    watch: EvoWatch | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    decided_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        if self.finding_id != "": out['findingId'] = self.finding_id
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        if self.asset_name != "": out['assetName'] = self.asset_name
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.language != "": out['language'] = self.language
        if self.preferences: out['preferences'] = list(self.preferences)
        if self.refine_round != 0: out['refineRound'] = self.refine_round
        if self.refine_history: out['refineHistory'] = _wire_struct_list(self.refine_history)
        out['title'] = self.title
        if self.rationale != "": out['rationale'] = self.rationale
        if self.review is not None: out['review'] = (self.review.to_wire() if self.review is not None else None)
        out['baseContent'] = self.base_content
        out['baseHash'] = self.base_hash
        if self.base_version != 0: out['baseVersion'] = self.base_version
        if self.base_catalog_hash != "": out['baseCatalogHash'] = self.base_catalog_hash
        out['revision'] = self.revision
        if self.candidate_content != "": out['candidateContent'] = self.candidate_content
        out['status'] = self.status
        if self.model != "": out['model'] = self.model
        if self.replays: out['replays'] = _wire_struct_list(self.replays)
        if self.expected_replays != 0: out['expectedReplays'] = self.expected_replays
        out['summary'] = _wire_struct(self.summary)
        if self.semantic_judge is not None: out['semanticJudge'] = (self.semantic_judge.to_wire() if self.semantic_judge is not None else None)
        if self.auto_release_blocked != "": out['autoReleaseBlocked'] = self.auto_release_blocked
        if self.error != "": out['error'] = self.error
        if self.created_by != 0: out['createdBy'] = self.created_by
        if self.decided_by != 0: out['decidedBy'] = self.decided_by
        if self.decision_note != "": out['decisionNote'] = self.decision_note
        if self.released_version != 0: out['releasedVersion'] = self.released_version
        if self.canary is not None: out['canary'] = (self.canary.to_wire() if self.canary is not None else None)
        if self.watch is not None: out['watch'] = (self.watch.to_wire() if self.watch is not None else None)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        out['decidedAt'] = _wire_time(self.decided_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoProposal:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoProposal")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            finding_id=_dec_string(_get(data, 'findingId')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            language=_dec_string(_get(data, 'language')),
            preferences=_dec_str_list(_get(data, 'preferences')),
            refine_round=_dec_int(_get(data, 'refineRound')),
            refine_history=[_dec_struct(EvoRefineAttempt, x) for x in _dec_list(_get(data, 'refineHistory'))],
            title=_dec_string(_get(data, 'title')),
            rationale=_dec_string(_get(data, 'rationale')),
            review=_dec_opt_struct(EvoChangeReview, _get(data, 'review')),
            base_content=_dec_string(_get(data, 'baseContent')),
            base_hash=_dec_string(_get(data, 'baseHash')),
            base_version=_dec_int(_get(data, 'baseVersion')),
            base_catalog_hash=_dec_string(_get(data, 'baseCatalogHash')),
            revision=_dec_int(_get(data, 'revision')),
            candidate_content=_dec_string(_get(data, 'candidateContent')),
            status=_dec_string(_get(data, 'status')),
            model=_dec_string(_get(data, 'model')),
            replays=[_dec_struct(EvoReplay, x) for x in _dec_list(_get(data, 'replays'))],
            expected_replays=_dec_int(_get(data, 'expectedReplays')),
            summary=_dec_struct(EvoReplaySummary, _get(data, 'summary')),
            semantic_judge=_dec_opt_struct(EvoSemanticComparison, _get(data, 'semanticJudge')),
            auto_release_blocked=_dec_string(_get(data, 'autoReleaseBlocked')),
            error=_dec_string(_get(data, 'error')),
            created_by=_dec_int(_get(data, 'createdBy')),
            decided_by=_dec_int(_get(data, 'decidedBy')),
            decision_note=_dec_string(_get(data, 'decisionNote')),
            released_version=_dec_int(_get(data, 'releasedVersion')),
            canary=_dec_opt_struct(EvoCanary, _get(data, 'canary')),
            watch=_dec_opt_struct(EvoWatch, _get(data, 'watch')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            decided_at=_parse_time(_get(data, 'decidedAt')),
        )
        return obj


@dataclass
class EvoQueueItem:
    id: str = ""
    project_id: str = ""
    finding_id: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    title: str = ""
    status: str = ""
    model: str = ""
    proposal_id: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['findingId'] = self.finding_id
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        if self.asset_name != "": out['assetName'] = self.asset_name
        out['title'] = self.title
        out['status'] = self.status
        if self.model != "": out['model'] = self.model
        if self.proposal_id != "": out['proposalId'] = self.proposal_id
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoQueueItem:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoQueueItem")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            finding_id=_dec_string(_get(data, 'findingId')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            title=_dec_string(_get(data, 'title')),
            status=_dec_string(_get(data, 'status')),
            model=_dec_string(_get(data, 'model')),
            proposal_id=_dec_string(_get(data, 'proposalId')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class EvoRefineAttempt:
    round: int = 0
    title: str = ""
    rationale: str = ""
    verdict: str = ""
    candidate_content: str = ""
    summary: EvoReplaySummary = field(default_factory=EvoReplaySummary)
    finished_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['round'] = self.round
        if self.title != "": out['title'] = self.title
        if self.rationale != "": out['rationale'] = self.rationale
        if self.verdict != "": out['verdict'] = self.verdict
        if self.candidate_content != "": out['candidateContent'] = self.candidate_content
        out['summary'] = _wire_struct(self.summary)
        out['finishedAt'] = _wire_time(self.finished_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoRefineAttempt:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoRefineAttempt")
        obj = cls(
            round=_dec_int(_get(data, 'round')),
            title=_dec_string(_get(data, 'title')),
            rationale=_dec_string(_get(data, 'rationale')),
            verdict=_dec_string(_get(data, 'verdict')),
            candidate_content=_dec_string(_get(data, 'candidateContent')),
            summary=_dec_struct(EvoReplaySummary, _get(data, 'summary')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
        )
        return obj


@dataclass
class EvoReplay:
    id: str = ""
    proposal_id: str = ""
    project_id: str = ""
    group: str = ""
    source_run_id: str = ""
    source_status: str = ""
    source_score: int = 0
    run_id: str = ""
    status: str = ""
    score: int = 0
    outcome: str = ""
    error: str = ""
    overrides: EvoAssetOverride = field(default_factory=EvoAssetOverride)
    reused_nodes: list[str] = field(default_factory=list)
    source_measurements: EvoReplayMeasurements | None = None
    replay_measurements: EvoReplayMeasurements | None = None
    source_process_score: EvoRunProcessScore | None = None
    replay_process_score: EvoRunProcessScore | None = None
    assertion_report: EvoRunAssertionReport | None = None
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    waiting_since: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['proposalId'] = self.proposal_id
        if self.project_id != "": out['projectId'] = self.project_id
        out['group'] = self.group
        out['sourceRunId'] = self.source_run_id
        if self.source_status != "": out['sourceStatus'] = self.source_status
        out['sourceScore'] = self.source_score
        if self.run_id != "": out['runId'] = self.run_id
        out['status'] = self.status
        out['score'] = self.score
        if self.outcome != "": out['outcome'] = self.outcome
        if self.error != "": out['error'] = self.error
        out['overrides'] = _wire_struct(self.overrides)
        if self.reused_nodes: out['reusedNodes'] = list(self.reused_nodes)
        if self.source_measurements is not None: out['sourceMeasurements'] = (self.source_measurements.to_wire() if self.source_measurements is not None else None)
        if self.replay_measurements is not None: out['replayMeasurements'] = (self.replay_measurements.to_wire() if self.replay_measurements is not None else None)
        if self.source_process_score is not None: out['sourceProcessScore'] = (self.source_process_score.to_wire() if self.source_process_score is not None else None)
        if self.replay_process_score is not None: out['replayProcessScore'] = (self.replay_process_score.to_wire() if self.replay_process_score is not None else None)
        if self.assertion_report is not None: out['assertionReport'] = (self.assertion_report.to_wire() if self.assertion_report is not None else None)
        out['startedAt'] = _wire_time(self.started_at)
        out['finishedAt'] = _wire_time(self.finished_at)
        out['waitingSince'] = _wire_time(self.waiting_since)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoReplay:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoReplay")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            proposal_id=_dec_string(_get(data, 'proposalId')),
            project_id=_dec_string(_get(data, 'projectId')),
            group=_dec_string(_get(data, 'group')),
            source_run_id=_dec_string(_get(data, 'sourceRunId')),
            source_status=_dec_string(_get(data, 'sourceStatus')),
            source_score=_dec_int(_get(data, 'sourceScore')),
            run_id=_dec_string(_get(data, 'runId')),
            status=_dec_string(_get(data, 'status')),
            score=_dec_int(_get(data, 'score')),
            outcome=_dec_string(_get(data, 'outcome')),
            error=_dec_string(_get(data, 'error')),
            overrides=_dec_struct(EvoAssetOverride, _get(data, 'overrides')),
            reused_nodes=_dec_str_list(_get(data, 'reusedNodes')),
            source_measurements=_dec_opt_struct(EvoReplayMeasurements, _get(data, 'sourceMeasurements')),
            replay_measurements=_dec_opt_struct(EvoReplayMeasurements, _get(data, 'replayMeasurements')),
            source_process_score=_dec_opt_struct(EvoRunProcessScore, _get(data, 'sourceProcessScore')),
            replay_process_score=_dec_opt_struct(EvoRunProcessScore, _get(data, 'replayProcessScore')),
            assertion_report=_dec_opt_struct(EvoRunAssertionReport, _get(data, 'assertionReport')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            waiting_since=_parse_time(_get(data, 'waitingSince')),
        )
        return obj


@dataclass
class EvoReplayMeasurements:
    tokens: int | None = None
    tool_calls: int | None = None
    execution_ms: int | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.tokens is not None: out['tokens'] = self.tokens
        if self.tool_calls is not None: out['toolCalls'] = self.tool_calls
        if self.execution_ms is not None: out['executionMs'] = self.execution_ms
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoReplayMeasurements:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoReplayMeasurements")
        obj = cls(
            tokens=_dec_opt_int(_get(data, 'tokens')),
            tool_calls=_dec_opt_int(_get(data, 'toolCalls')),
            execution_ms=_dec_opt_int(_get(data, 'executionMs')),
        )
        return obj


@dataclass
class EvoRunAssertionReport:
    configured: bool = False
    total: int = 0
    passed: int = 0
    all_passed: bool = False
    results: list[EvoAssertionResult] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['configured'] = self.configured
        out['total'] = self.total
        out['passed'] = self.passed
        out['allPassed'] = self.all_passed
        if self.results: out['results'] = _wire_struct_list(self.results)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoRunAssertionReport:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoRunAssertionReport")
        obj = cls(
            configured=_dec_bool(_get(data, 'configured')),
            total=_dec_int(_get(data, 'total')),
            passed=_dec_int(_get(data, 'passed')),
            all_passed=_dec_bool(_get(data, 'allPassed')),
            results=[_dec_struct(EvoAssertionResult, x) for x in _dec_list(_get(data, 'results'))],
        )
        return obj


@dataclass
class EvoRunProcessScore:
    scorer_version: str = ""
    score: int = 0
    baseline_ready: bool = False
    dimensions: dict[str, int] = field(default_factory=dict)
    deductions: list[EvoScoreDeduction] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['scorerVersion'] = self.scorer_version
        out['score'] = self.score
        out['baselineReady'] = self.baseline_ready
        if self.dimensions: out['dimensions'] = (dict(self.dimensions) if self.dimensions is not None else None)
        if self.deductions: out['deductions'] = _wire_struct_list(self.deductions)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoRunProcessScore:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoRunProcessScore")
        obj = cls(
            scorer_version=_dec_string(_get(data, 'scorerVersion')),
            score=_dec_int(_get(data, 'score')),
            baseline_ready=_dec_bool(_get(data, 'baselineReady')),
            dimensions=_dec_int_map(_get(data, 'dimensions')),
            deductions=[_dec_struct(EvoScoreDeduction, x) for x in _dec_list(_get(data, 'deductions'))],
        )
        return obj


@dataclass
class EvoSOPAssetRef:
    kind: str = ""
    id: str = ""
    name: str = ""
    current_version: int = 0
    version_count: int = 0
    read_only: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['kind'] = self.kind
        out['id'] = self.id
        out['name'] = self.name
        if self.current_version != 0: out['currentVersion'] = self.current_version
        if self.version_count != 0: out['versionCount'] = self.version_count
        if self.read_only: out['readOnly'] = self.read_only
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPAssetRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPAssetRef")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            current_version=_dec_int(_get(data, 'currentVersion')),
            version_count=_dec_int(_get(data, 'versionCount')),
            read_only=_dec_bool(_get(data, 'readOnly')),
        )
        return obj


@dataclass
class EvoSOPChangeFile:
    path: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    lines: list[list[str]] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['path'] = self.path
        if self.asset_kind != "": out['assetKind'] = self.asset_kind
        if self.asset_id != "": out['assetId'] = self.asset_id
        if self.asset_name != "": out['assetName'] = self.asset_name
        out['lines'] = ([_wire_pair(x) for x in self.lines] if self.lines is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPChangeFile:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPChangeFile")
        obj = cls(
            path=_dec_string(_get(data, 'path')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            lines=[_dec_pair(x) for x in _dec_list(_get(data, 'lines'))],
        )
        return obj


@dataclass
class EvoSOPMetrics:
    runs: int = 0
    total_tokens: int = 0
    avg_tokens: int = 0
    total_tools: int = 0
    avg_tools: float = 0
    avg_duration: float = 0
    clean_count: int = 0
    clean_rate: float = 0
    score: int | None = None
    scored_runs: int = 0
    score_source: str = ""
    scorer_version: str = ""
    baseline_score: int | None = None
    baseline_ready: bool = False
    assertion_checked: int = 0
    assertion_passed: int = 0
    assertion_pass_rate: float | None = None
    deductions: list[EvoScoreDeduction] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runs'] = self.runs
        out['totalTokens'] = self.total_tokens
        out['avgTokens'] = self.avg_tokens
        out['totalTools'] = self.total_tools
        out['avgTools'] = self.avg_tools
        out['avgDuration'] = self.avg_duration
        out['cleanCount'] = self.clean_count
        out['cleanRate'] = self.clean_rate
        if self.score is not None: out['score'] = self.score
        out['scoredRuns'] = self.scored_runs
        if self.score_source != "": out['scoreSource'] = self.score_source
        if self.scorer_version != "": out['scorerVersion'] = self.scorer_version
        if self.baseline_score is not None: out['baselineScore'] = self.baseline_score
        if self.baseline_ready: out['baselineReady'] = self.baseline_ready
        if self.assertion_checked != 0: out['assertionChecked'] = self.assertion_checked
        if self.assertion_passed != 0: out['assertionPassed'] = self.assertion_passed
        if self.assertion_pass_rate is not None: out['assertionPassRate'] = self.assertion_pass_rate
        if self.deductions: out['deductions'] = _wire_struct_list(self.deductions)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPMetrics:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPMetrics")
        obj = cls(
            runs=_dec_int(_get(data, 'runs')),
            total_tokens=_dec_int(_get(data, 'totalTokens')),
            avg_tokens=_dec_int(_get(data, 'avgTokens')),
            total_tools=_dec_int(_get(data, 'totalTools')),
            avg_tools=_dec_float(_get(data, 'avgTools')),
            avg_duration=_dec_float(_get(data, 'avgDuration')),
            clean_count=_dec_int(_get(data, 'cleanCount')),
            clean_rate=_dec_float(_get(data, 'cleanRate')),
            score=_dec_opt_int(_get(data, 'score')),
            scored_runs=_dec_int(_get(data, 'scoredRuns')),
            score_source=_dec_string(_get(data, 'scoreSource')),
            scorer_version=_dec_string(_get(data, 'scorerVersion')),
            baseline_score=_dec_opt_int(_get(data, 'baselineScore')),
            baseline_ready=_dec_bool(_get(data, 'baselineReady')),
            assertion_checked=_dec_int(_get(data, 'assertionChecked')),
            assertion_passed=_dec_int(_get(data, 'assertionPassed')),
            assertion_pass_rate=_dec_opt_float(_get(data, 'assertionPassRate')),
            deductions=[_dec_struct(EvoScoreDeduction, x) for x in _dec_list(_get(data, 'deductions'))],
        )
        return obj


@dataclass
class EvoSOPDetail:
    workflow_id: str = ""
    workflow_name: str = ""
    description: str = ""
    current_version: str = ""
    enabled: bool = False
    preferences: list[str] = field(default_factory=list)
    batch_size: int = 0
    model: str = ""
    stage: str = ""
    pending_runs: int = 0
    consecutive_no_gain: int = 0
    sleep_stage: int = 0
    sleeping_until: dt.datetime | None = None
    sleep_reason: str = ""
    auto_block_reason: str = ""
    last_run_note: str = ""
    latest_metrics: EvoSOPMetrics = field(default_factory=EvoSOPMetrics)
    assertion_count: int = 0
    auto_release_allowed: bool = False
    score_baseline: EvoSOPScoreBaseline | None = None
    active_proposal_id: str = ""
    open_findings: int = 0
    versions: list[EvoSOPVersionPoint] = field(default_factory=list)
    gray_rounds: list[EvoSOPGrayRound] = field(default_factory=list)
    active_proposal: EvoProposal | None = None
    last_proposal: EvoProposal | None = None
    batch_metrics: EvoSOPMetrics | None = None
    problems: list[EvoSOPProblemItem] = field(default_factory=list)
    change_files: list[EvoSOPChangeFile] = field(default_factory=list)
    recent_edits: list[EvoSOPExternalEdit] = field(default_factory=list)
    assets: list[EvoSOPAssetRef] = field(default_factory=list)
    assertions: list[EvoSOPAssertion] = field(default_factory=list)
    latest_score_trace: list[EvoScoreDeduction] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['workflowId'] = self.workflow_id
        out['workflowName'] = self.workflow_name
        if self.description != "": out['description'] = self.description
        out['currentVersion'] = self.current_version
        out['enabled'] = self.enabled
        out['preferences'] = list(self.preferences)
        out['batchSize'] = self.batch_size
        if self.model != "": out['model'] = self.model
        out['stage'] = self.stage
        out['pendingRuns'] = self.pending_runs
        if self.consecutive_no_gain != 0: out['consecutiveNoGain'] = self.consecutive_no_gain
        if self.sleep_stage != 0: out['sleepStage'] = self.sleep_stage
        out['sleepingUntil'] = _wire_time(self.sleeping_until)
        if self.sleep_reason != "": out['sleepReason'] = self.sleep_reason
        if self.auto_block_reason != "": out['autoBlockReason'] = self.auto_block_reason
        if self.last_run_note != "": out['lastRunNote'] = self.last_run_note
        out['latestMetrics'] = _wire_struct(self.latest_metrics)
        if self.assertion_count != 0: out['assertionCount'] = self.assertion_count
        if self.auto_release_allowed: out['autoReleaseAllowed'] = self.auto_release_allowed
        if self.score_baseline is not None: out['scoreBaseline'] = (self.score_baseline.to_wire() if self.score_baseline is not None else None)
        if self.active_proposal_id != "": out['activeProposalId'] = self.active_proposal_id
        if self.open_findings != 0: out['openFindings'] = self.open_findings
        out['versions'] = _wire_struct_list(self.versions)
        out['grayRounds'] = _wire_struct_list(self.gray_rounds)
        if self.active_proposal is not None: out['activeProposal'] = (self.active_proposal.to_wire() if self.active_proposal is not None else None)
        if self.last_proposal is not None: out['lastProposal'] = (self.last_proposal.to_wire() if self.last_proposal is not None else None)
        if self.batch_metrics is not None: out['batchMetrics'] = (self.batch_metrics.to_wire() if self.batch_metrics is not None else None)
        if self.problems: out['problems'] = _wire_struct_list(self.problems)
        if self.change_files: out['changeFiles'] = _wire_struct_list(self.change_files)
        if self.recent_edits: out['recentEdits'] = _wire_struct_list(self.recent_edits)
        if self.assets: out['assets'] = _wire_struct_list(self.assets)
        if self.assertions: out['assertions'] = _wire_struct_list(self.assertions)
        if self.latest_score_trace: out['latestScoreTrace'] = _wire_struct_list(self.latest_score_trace)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPDetail:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPDetail")
        obj = cls(
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            description=_dec_string(_get(data, 'description')),
            current_version=_dec_string(_get(data, 'currentVersion')),
            enabled=_dec_bool(_get(data, 'enabled')),
            preferences=_dec_str_list(_get(data, 'preferences')),
            batch_size=_dec_int(_get(data, 'batchSize')),
            model=_dec_string(_get(data, 'model')),
            stage=_dec_string(_get(data, 'stage')),
            pending_runs=_dec_int(_get(data, 'pendingRuns')),
            consecutive_no_gain=_dec_int(_get(data, 'consecutiveNoGain')),
            sleep_stage=_dec_int(_get(data, 'sleepStage')),
            sleeping_until=_parse_time(_get(data, 'sleepingUntil')),
            sleep_reason=_dec_string(_get(data, 'sleepReason')),
            auto_block_reason=_dec_string(_get(data, 'autoBlockReason')),
            last_run_note=_dec_string(_get(data, 'lastRunNote')),
            latest_metrics=_dec_struct(EvoSOPMetrics, _get(data, 'latestMetrics')),
            assertion_count=_dec_int(_get(data, 'assertionCount')),
            auto_release_allowed=_dec_bool(_get(data, 'autoReleaseAllowed')),
            score_baseline=_dec_opt_struct(EvoSOPScoreBaseline, _get(data, 'scoreBaseline')),
            active_proposal_id=_dec_string(_get(data, 'activeProposalId')),
            open_findings=_dec_int(_get(data, 'openFindings')),
            versions=[_dec_struct(EvoSOPVersionPoint, x) for x in _dec_list(_get(data, 'versions'))],
            gray_rounds=[_dec_struct(EvoSOPGrayRound, x) for x in _dec_list(_get(data, 'grayRounds'))],
            active_proposal=_dec_opt_struct(EvoProposal, _get(data, 'activeProposal')),
            last_proposal=_dec_opt_struct(EvoProposal, _get(data, 'lastProposal')),
            batch_metrics=_dec_opt_struct(EvoSOPMetrics, _get(data, 'batchMetrics')),
            problems=[_dec_struct(EvoSOPProblemItem, x) for x in _dec_list(_get(data, 'problems'))],
            change_files=[_dec_struct(EvoSOPChangeFile, x) for x in _dec_list(_get(data, 'changeFiles'))],
            recent_edits=[_dec_struct(EvoSOPExternalEdit, x) for x in _dec_list(_get(data, 'recentEdits'))],
            assets=[_dec_struct(EvoSOPAssetRef, x) for x in _dec_list(_get(data, 'assets'))],
            assertions=[_dec_struct(EvoSOPAssertion, x) for x in _dec_list(_get(data, 'assertions'))],
            latest_score_trace=[_dec_struct(EvoScoreDeduction, x) for x in _dec_list(_get(data, 'latestScoreTrace'))],
        )
        return obj


@dataclass
class EvoSOPExternalEdit:
    id: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    version: int = 0
    source: str = ""
    note: str = ""
    created_at: dt.datetime | None = None
    diff: EvoSOPChangeFile = field(default_factory=EvoSOPChangeFile)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        out['assetName'] = self.asset_name
        out['version'] = self.version
        out['source'] = self.source
        if self.note != "": out['note'] = self.note
        out['createdAt'] = _wire_time(self.created_at)
        out['diff'] = _wire_struct(self.diff)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPExternalEdit:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPExternalEdit")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            version=_dec_int(_get(data, 'version')),
            source=_dec_string(_get(data, 'source')),
            note=_dec_string(_get(data, 'note')),
            created_at=_parse_time(_get(data, 'createdAt')),
            diff=_dec_struct(EvoSOPChangeFile, _get(data, 'diff')),
        )
        return obj


@dataclass
class EvoSOPGrayRound:
    proposal_id: str = ""
    base_version: str = ""
    target: str = ""
    status: str = ""
    published: bool = False
    percent: int = 0
    min_runs: int = 0
    control: EvoSOPMetrics = field(default_factory=EvoSOPMetrics)
    candidate: EvoSOPMetrics = field(default_factory=EvoSOPMetrics)
    recent_runs: list[EvoSOPGrayRunEvent] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['proposalId'] = self.proposal_id
        out['baseVersion'] = self.base_version
        out['target'] = self.target
        out['status'] = self.status
        if self.published: out['published'] = self.published
        if self.percent != 0: out['percent'] = self.percent
        if self.min_runs != 0: out['minRuns'] = self.min_runs
        out['control'] = _wire_struct(self.control)
        out['candidate'] = _wire_struct(self.candidate)
        if self.recent_runs: out['recentRuns'] = _wire_struct_list(self.recent_runs)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPGrayRound:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPGrayRound")
        obj = cls(
            proposal_id=_dec_string(_get(data, 'proposalId')),
            base_version=_dec_string(_get(data, 'baseVersion')),
            target=_dec_string(_get(data, 'target')),
            status=_dec_string(_get(data, 'status')),
            published=_dec_bool(_get(data, 'published')),
            percent=_dec_int(_get(data, 'percent')),
            min_runs=_dec_int(_get(data, 'minRuns')),
            control=_dec_struct(EvoSOPMetrics, _get(data, 'control')),
            candidate=_dec_struct(EvoSOPMetrics, _get(data, 'candidate')),
            recent_runs=[_dec_struct(EvoSOPGrayRunEvent, x) for x in _dec_list(_get(data, 'recentRuns'))],
        )
        return obj


@dataclass
class EvoSOPGrayRunEvent:
    run_id: str = ""
    group: str = ""
    tokens: int = 0
    tools: int = 0
    duration: float = 0
    clean: bool = False
    score: int | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runId'] = self.run_id
        out['group'] = self.group
        out['tokens'] = self.tokens
        out['tools'] = self.tools
        out['duration'] = self.duration
        out['clean'] = self.clean
        if self.score is not None: out['score'] = self.score
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPGrayRunEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPGrayRunEvent")
        obj = cls(
            run_id=_dec_string(_get(data, 'runId')),
            group=_dec_string(_get(data, 'group')),
            tokens=_dec_int(_get(data, 'tokens')),
            tools=_dec_int(_get(data, 'tools')),
            duration=_dec_float(_get(data, 'duration')),
            clean=_dec_bool(_get(data, 'clean')),
            score=_dec_opt_int(_get(data, 'score')),
        )
        return obj


@dataclass
class EvoSOPPolicy:
    workflow_id: str = ""
    project_id: str = ""
    enabled: bool = False
    preferences: list[str] = field(default_factory=list)
    batch_size: int = 0
    model: str = ""
    assertions: list[EvoSOPAssertion] = field(default_factory=list)
    score_baseline: EvoSOPScoreBaseline | None = None
    consecutive_no_gain: int = 0
    sleep_stage: int = 0
    sleeping_until: dt.datetime | None = None
    sleep_reason: str = ""
    updated_by: int = 0
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['workflowId'] = self.workflow_id
        out['projectId'] = self.project_id
        out['enabled'] = self.enabled
        out['preferences'] = list(self.preferences)
        out['batchSize'] = self.batch_size
        if self.model != "": out['model'] = self.model
        if self.assertions: out['assertions'] = _wire_struct_list(self.assertions)
        if self.score_baseline is not None: out['scoreBaseline'] = (self.score_baseline.to_wire() if self.score_baseline is not None else None)
        if self.consecutive_no_gain != 0: out['consecutiveNoGain'] = self.consecutive_no_gain
        if self.sleep_stage != 0: out['sleepStage'] = self.sleep_stage
        out['sleepingUntil'] = _wire_time(self.sleeping_until)
        if self.sleep_reason != "": out['sleepReason'] = self.sleep_reason
        if self.updated_by != 0: out['updatedBy'] = self.updated_by
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPPolicy")
        obj = cls(
            workflow_id=_dec_string(_get(data, 'workflowId')),
            project_id=_dec_string(_get(data, 'projectId')),
            enabled=_dec_bool(_get(data, 'enabled')),
            preferences=_dec_str_list(_get(data, 'preferences')),
            batch_size=_dec_int(_get(data, 'batchSize')),
            model=_dec_string(_get(data, 'model')),
            assertions=[_dec_struct(EvoSOPAssertion, x) for x in _dec_list(_get(data, 'assertions'))],
            score_baseline=_dec_opt_struct(EvoSOPScoreBaseline, _get(data, 'scoreBaseline')),
            consecutive_no_gain=_dec_int(_get(data, 'consecutiveNoGain')),
            sleep_stage=_dec_int(_get(data, 'sleepStage')),
            sleeping_until=_parse_time(_get(data, 'sleepingUntil')),
            sleep_reason=_dec_string(_get(data, 'sleepReason')),
            updated_by=_dec_int(_get(data, 'updatedBy')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class EvoSOPProblemItem:
    key: str = ""
    title: str = ""
    detail: str = ""
    fix: str = ""
    hits: int = 0
    runs: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.key != "": out['key'] = self.key
        out['title'] = self.title
        if self.detail != "": out['detail'] = self.detail
        if self.fix != "": out['fix'] = self.fix
        out['hits'] = self.hits
        out['runs'] = self.runs
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPProblemItem:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPProblemItem")
        obj = cls(
            key=_dec_string(_get(data, 'key')),
            title=_dec_string(_get(data, 'title')),
            detail=_dec_string(_get(data, 'detail')),
            fix=_dec_string(_get(data, 'fix')),
            hits=_dec_int(_get(data, 'hits')),
            runs=_dec_int(_get(data, 'runs')),
        )
        return obj


@dataclass
class EvoSOPScoreBaseline:
    scorer_version: str = ""
    frozen_at: dt.datetime | None = None
    sample_runs: int = 0
    baseline_ready: bool = False
    median_tokens: int = 0
    median_tools: float = 0
    median_duration_sec: float = 0
    baseline_score: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['scorerVersion'] = self.scorer_version
        out['frozenAt'] = _wire_time(self.frozen_at)
        out['sampleRuns'] = self.sample_runs
        out['baselineReady'] = self.baseline_ready
        if self.median_tokens != 0: out['medianTokens'] = self.median_tokens
        if self.median_tools != 0: out['medianTools'] = self.median_tools
        if self.median_duration_sec != 0: out['medianDurationSec'] = self.median_duration_sec
        out['baselineScore'] = self.baseline_score
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPScoreBaseline:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPScoreBaseline")
        obj = cls(
            scorer_version=_dec_string(_get(data, 'scorerVersion')),
            frozen_at=_parse_time(_get(data, 'frozenAt')),
            sample_runs=_dec_int(_get(data, 'sampleRuns')),
            baseline_ready=_dec_bool(_get(data, 'baselineReady')),
            median_tokens=_dec_int(_get(data, 'medianTokens')),
            median_tools=_dec_float(_get(data, 'medianTools')),
            median_duration_sec=_dec_float(_get(data, 'medianDurationSec')),
            baseline_score=_dec_int(_get(data, 'baselineScore')),
        )
        return obj


@dataclass
class EvoSOPSummary:
    workflow_id: str = ""
    workflow_name: str = ""
    description: str = ""
    current_version: str = ""
    enabled: bool = False
    preferences: list[str] = field(default_factory=list)
    batch_size: int = 0
    model: str = ""
    stage: str = ""
    pending_runs: int = 0
    consecutive_no_gain: int = 0
    sleep_stage: int = 0
    sleeping_until: dt.datetime | None = None
    sleep_reason: str = ""
    auto_block_reason: str = ""
    last_run_note: str = ""
    latest_metrics: EvoSOPMetrics = field(default_factory=EvoSOPMetrics)
    assertion_count: int = 0
    auto_release_allowed: bool = False
    score_baseline: EvoSOPScoreBaseline | None = None
    active_proposal_id: str = ""
    open_findings: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['workflowId'] = self.workflow_id
        out['workflowName'] = self.workflow_name
        if self.description != "": out['description'] = self.description
        out['currentVersion'] = self.current_version
        out['enabled'] = self.enabled
        out['preferences'] = list(self.preferences)
        out['batchSize'] = self.batch_size
        if self.model != "": out['model'] = self.model
        out['stage'] = self.stage
        out['pendingRuns'] = self.pending_runs
        if self.consecutive_no_gain != 0: out['consecutiveNoGain'] = self.consecutive_no_gain
        if self.sleep_stage != 0: out['sleepStage'] = self.sleep_stage
        out['sleepingUntil'] = _wire_time(self.sleeping_until)
        if self.sleep_reason != "": out['sleepReason'] = self.sleep_reason
        if self.auto_block_reason != "": out['autoBlockReason'] = self.auto_block_reason
        if self.last_run_note != "": out['lastRunNote'] = self.last_run_note
        out['latestMetrics'] = _wire_struct(self.latest_metrics)
        if self.assertion_count != 0: out['assertionCount'] = self.assertion_count
        if self.auto_release_allowed: out['autoReleaseAllowed'] = self.auto_release_allowed
        if self.score_baseline is not None: out['scoreBaseline'] = (self.score_baseline.to_wire() if self.score_baseline is not None else None)
        if self.active_proposal_id != "": out['activeProposalId'] = self.active_proposal_id
        if self.open_findings != 0: out['openFindings'] = self.open_findings
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPSummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPSummary")
        obj = cls(
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            description=_dec_string(_get(data, 'description')),
            current_version=_dec_string(_get(data, 'currentVersion')),
            enabled=_dec_bool(_get(data, 'enabled')),
            preferences=_dec_str_list(_get(data, 'preferences')),
            batch_size=_dec_int(_get(data, 'batchSize')),
            model=_dec_string(_get(data, 'model')),
            stage=_dec_string(_get(data, 'stage')),
            pending_runs=_dec_int(_get(data, 'pendingRuns')),
            consecutive_no_gain=_dec_int(_get(data, 'consecutiveNoGain')),
            sleep_stage=_dec_int(_get(data, 'sleepStage')),
            sleeping_until=_parse_time(_get(data, 'sleepingUntil')),
            sleep_reason=_dec_string(_get(data, 'sleepReason')),
            auto_block_reason=_dec_string(_get(data, 'autoBlockReason')),
            last_run_note=_dec_string(_get(data, 'lastRunNote')),
            latest_metrics=_dec_struct(EvoSOPMetrics, _get(data, 'latestMetrics')),
            assertion_count=_dec_int(_get(data, 'assertionCount')),
            auto_release_allowed=_dec_bool(_get(data, 'autoReleaseAllowed')),
            score_baseline=_dec_opt_struct(EvoSOPScoreBaseline, _get(data, 'scoreBaseline')),
            active_proposal_id=_dec_string(_get(data, 'activeProposalId')),
            open_findings=_dec_int(_get(data, 'openFindings')),
        )
        return obj


@dataclass
class EvoSOPVersionPoint:
    version: str = ""
    current: bool = False
    source: str = ""
    change_note: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    asset_name: str = ""
    rollback_version: int = 0
    metrics: EvoSOPMetrics = field(default_factory=EvoSOPMetrics)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['version'] = self.version
        if self.current: out['current'] = self.current
        if self.source != "": out['source'] = self.source
        if self.change_note != "": out['changeNote'] = self.change_note
        if self.asset_kind != "": out['assetKind'] = self.asset_kind
        if self.asset_id != "": out['assetId'] = self.asset_id
        if self.asset_name != "": out['assetName'] = self.asset_name
        if self.rollback_version != 0: out['rollbackVersion'] = self.rollback_version
        out['metrics'] = _wire_struct(self.metrics)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSOPVersionPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSOPVersionPoint")
        obj = cls(
            version=_dec_string(_get(data, 'version')),
            current=_dec_bool(_get(data, 'current')),
            source=_dec_string(_get(data, 'source')),
            change_note=_dec_string(_get(data, 'changeNote')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            asset_name=_dec_string(_get(data, 'assetName')),
            rollback_version=_dec_int(_get(data, 'rollbackVersion')),
            metrics=_dec_struct(EvoSOPMetrics, _get(data, 'metrics')),
        )
        return obj


@dataclass
class EvoSample:
    project_id: str = ""
    run_id: str = ""
    workflow_id: str = ""
    note: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['projectId'] = self.project_id
        out['runId'] = self.run_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.note != "": out['note'] = self.note
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSample:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSample")
        obj = cls(
            project_id=_dec_string(_get(data, 'projectId')),
            run_id=_dec_string(_get(data, 'runId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            note=_dec_string(_get(data, 'note')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class EvoScoreDeduction:
    dimension: str = ""
    label: str = ""
    delta: int = 0
    reason: str = ""
    run_id: str = ""
    node_id: str = ""
    event_ref: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['dimension'] = self.dimension
        out['label'] = self.label
        out['delta'] = self.delta
        out['reason'] = self.reason
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.event_ref != "": out['eventRef'] = self.event_ref
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoScoreDeduction:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoScoreDeduction")
        obj = cls(
            dimension=_dec_string(_get(data, 'dimension')),
            label=_dec_string(_get(data, 'label')),
            delta=_dec_int(_get(data, 'delta')),
            reason=_dec_string(_get(data, 'reason')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            event_ref=_dec_string(_get(data, 'eventRef')),
        )
        return obj


@dataclass
class EvoSemanticCheckItem:
    criterion: str = ""
    old_pass: bool = False
    new_pass: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['criterion'] = self.criterion
        out['oldPass'] = self.old_pass
        out['newPass'] = self.new_pass
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSemanticCheckItem:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSemanticCheckItem")
        obj = cls(
            criterion=_dec_string(_get(data, 'criterion')),
            old_pass=_dec_bool(_get(data, 'oldPass')),
            new_pass=_dec_bool(_get(data, 'newPass')),
        )
        return obj


@dataclass
class EvoSemanticComparison:
    model: str = ""
    round1_winner: str = ""
    round2_winner: str = ""
    consistent: bool = False
    winner: str = ""
    checklist: list[EvoSemanticCheckItem] = field(default_factory=list)
    summary: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.model != "": out['model'] = self.model
        if self.round1_winner != "": out['round1Winner'] = self.round1_winner
        if self.round2_winner != "": out['round2Winner'] = self.round2_winner
        out['consistent'] = self.consistent
        out['winner'] = self.winner
        if self.checklist: out['checklist'] = _wire_struct_list(self.checklist)
        if self.summary != "": out['summary'] = self.summary
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSemanticComparison:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSemanticComparison")
        obj = cls(
            model=_dec_string(_get(data, 'model')),
            round1_winner=_dec_string(_get(data, 'round1Winner')),
            round2_winner=_dec_string(_get(data, 'round2Winner')),
            consistent=_dec_bool(_get(data, 'consistent')),
            winner=_dec_string(_get(data, 'winner')),
            checklist=[_dec_struct(EvoSemanticCheckItem, x) for x in _dec_list(_get(data, 'checklist'))],
            summary=_dec_string(_get(data, 'summary')),
        )
        return obj


@dataclass
class EvoSignal:
    id: str = ""
    project_id: str = ""
    run_id: str = ""
    node_id: str = ""
    kind: str = ""
    detail: str = ""
    user_id: int = 0
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.id != "": out['id'] = self.id
        if self.project_id != "": out['projectId'] = self.project_id
        out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        out['kind'] = self.kind
        if self.detail != "": out['detail'] = self.detail
        if self.user_id != 0: out['userId'] = self.user_id
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSignal:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSignal")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            kind=_dec_string(_get(data, 'kind')),
            detail=_dec_string(_get(data, 'detail')),
            user_id=_dec_int(_get(data, 'userId')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class EvoSignalCluster:
    id: str = ""
    kind: str = ""
    node_id: str = ""
    label: str = ""
    count: int = 0
    runs: int = 0
    run_id: str = ""
    first_seen_at: dt.datetime | None = None
    last_seen_at: dt.datetime | None = None
    trend: list[float] = field(default_factory=list)
    occurrences: list[EvoClusterOccurrence] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.id != "": out['id'] = self.id
        out['kind'] = self.kind
        if self.node_id != "": out['nodeId'] = self.node_id
        out['label'] = self.label
        out['count'] = self.count
        out['runs'] = self.runs
        if self.run_id != "": out['runId'] = self.run_id
        out['firstSeenAt'] = _wire_time(self.first_seen_at)
        out['lastSeenAt'] = _wire_time(self.last_seen_at)
        if self.trend: out['trend'] = list(self.trend)
        if self.occurrences: out['occurrences'] = _wire_struct_list(self.occurrences)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoSignalCluster:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoSignalCluster")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            kind=_dec_string(_get(data, 'kind')),
            node_id=_dec_string(_get(data, 'nodeId')),
            label=_dec_string(_get(data, 'label')),
            count=_dec_int(_get(data, 'count')),
            runs=_dec_int(_get(data, 'runs')),
            run_id=_dec_string(_get(data, 'runId')),
            first_seen_at=_parse_time(_get(data, 'firstSeenAt')),
            last_seen_at=_parse_time(_get(data, 'lastSeenAt')),
            trend=_dec_float_list(_get(data, 'trend')),
            occurrences=[_dec_struct(EvoClusterOccurrence, x) for x in _dec_list(_get(data, 'occurrences'))],
        )
        return obj


@dataclass
class EvoTriage:
    verdict: str = ""
    reason: str = ""
    runs: int = 0
    stale_runs: int = 0
    problem_runs: float = 0
    kinds: dict[str, int] = field(default_factory=dict)
    baseline_rate: float = 0
    rate: float = 0
    rate_low: float = 0
    rate_high: float = 0
    prob_worse: float = 0
    weekly_runs: float = 0
    weekly_excess: float = 0
    runs_to_decide: int = 0
    score: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['verdict'] = self.verdict
        out['reason'] = self.reason
        out['runs'] = self.runs
        if self.stale_runs != 0: out['staleRuns'] = self.stale_runs
        out['problemRuns'] = self.problem_runs
        if self.kinds: out['kinds'] = (dict(self.kinds) if self.kinds is not None else None)
        out['baselineRate'] = self.baseline_rate
        out['rate'] = self.rate
        out['rateLow'] = self.rate_low
        out['rateHigh'] = self.rate_high
        out['probWorse'] = self.prob_worse
        out['weeklyRuns'] = self.weekly_runs
        out['weeklyExcess'] = self.weekly_excess
        if self.runs_to_decide != 0: out['runsToDecide'] = self.runs_to_decide
        out['score'] = self.score
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoTriage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoTriage")
        obj = cls(
            verdict=_dec_string(_get(data, 'verdict')),
            reason=_dec_string(_get(data, 'reason')),
            runs=_dec_int(_get(data, 'runs')),
            stale_runs=_dec_int(_get(data, 'staleRuns')),
            problem_runs=_dec_float(_get(data, 'problemRuns')),
            kinds=_dec_int_map(_get(data, 'kinds')),
            baseline_rate=_dec_float(_get(data, 'baselineRate')),
            rate=_dec_float(_get(data, 'rate')),
            rate_low=_dec_float(_get(data, 'rateLow')),
            rate_high=_dec_float(_get(data, 'rateHigh')),
            prob_worse=_dec_float(_get(data, 'probWorse')),
            weekly_runs=_dec_float(_get(data, 'weeklyRuns')),
            weekly_excess=_dec_float(_get(data, 'weeklyExcess')),
            runs_to_decide=_dec_int(_get(data, 'runsToDecide')),
            score=_dec_float(_get(data, 'score')),
        )
        return obj


@dataclass
class EvoWatch:
    version: int = 0
    hash: str = ""
    prev_version: int = 0
    prev_hash: str = ""
    min_runs: int = 0
    status: str = ""
    started_at: dt.datetime | None = None
    checked_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    baseline_ready: bool = False
    baseline: EvoArmStats = field(default_factory=EvoArmStats)
    current: EvoArmStats = field(default_factory=EvoArmStats)
    prob_worse: float = 0
    verdict: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['version'] = self.version
        out['hash'] = self.hash
        out['prevVersion'] = self.prev_version
        out['prevHash'] = self.prev_hash
        out['minRuns'] = self.min_runs
        out['status'] = self.status
        out['startedAt'] = _wire_time(self.started_at)
        out['checkedAt'] = _wire_time(self.checked_at)
        out['endedAt'] = _wire_time(self.ended_at)
        if self.baseline_ready: out['baselineReady'] = self.baseline_ready
        out['baseline'] = _wire_struct(self.baseline)
        out['current'] = _wire_struct(self.current)
        out['probWorse'] = self.prob_worse
        if self.verdict != "": out['verdict'] = self.verdict
        return out

    @classmethod
    def from_wire(cls, data: Any) -> EvoWatch:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type EvoWatch")
        obj = cls(
            version=_dec_int(_get(data, 'version')),
            hash=_dec_string(_get(data, 'hash')),
            prev_version=_dec_int(_get(data, 'prevVersion')),
            prev_hash=_dec_string(_get(data, 'prevHash')),
            min_runs=_dec_int(_get(data, 'minRuns')),
            status=_dec_string(_get(data, 'status')),
            started_at=_parse_time(_get(data, 'startedAt')),
            checked_at=_parse_time(_get(data, 'checkedAt')),
            ended_at=_parse_time(_get(data, 'endedAt')),
            baseline_ready=_dec_bool(_get(data, 'baselineReady')),
            baseline=_dec_struct(EvoArmStats, _get(data, 'baseline')),
            current=_dec_struct(EvoArmStats, _get(data, 'current')),
            prob_worse=_dec_float(_get(data, 'probWorse')),
            verdict=_dec_string(_get(data, 'verdict')),
        )
        return obj


@dataclass
class ExecutorDefinition:
    id: str = ""
    name: str = ""
    project_id: str = ""
    kind: str = ""
    binary: str = ""
    args: list[str] = field(default_factory=list)
    protocol: str = ""
    model: str = ""
    effort: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        out['kind'] = self.kind
        out['binary'] = self.binary
        out['args'] = list(self.args)
        out['protocol'] = self.protocol
        if self.model != "": out['model'] = self.model
        if self.effort != "": out['effort'] = self.effort
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ExecutorDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ExecutorDefinition")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            kind=_dec_string(_get(data, 'kind')),
            binary=_dec_string(_get(data, 'binary')),
            args=_dec_str_list(_get(data, 'args')),
            protocol=_dec_string(_get(data, 'protocol')),
            model=_dec_string(_get(data, 'model')),
            effort=_dec_string(_get(data, 'effort')),
        )
        return obj


@dataclass
class ExternalRef:
    source_content_hash: str = ""
    source: str = ""
    external_id: str = ""
    external_iid: int = 0
    external_url: str = ""
    external_state: str = ""
    external_type: str = ""
    synced_at: dt.datetime | None = None
    imported: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.source_content_hash != "": out['sourceContentHash'] = self.source_content_hash
        out['source'] = self.source
        out['externalId'] = self.external_id
        out['externalIid'] = self.external_iid
        out['externalUrl'] = self.external_url
        out['externalState'] = self.external_state
        out['externalType'] = self.external_type
        out['syncedAt'] = _wire_time(self.synced_at)
        if self.imported: out['imported'] = self.imported
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ExternalRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ExternalRef")
        obj = cls(
            source_content_hash=_dec_string(_get(data, 'sourceContentHash')),
            source=_dec_string(_get(data, 'source')),
            external_id=_dec_string(_get(data, 'externalId')),
            external_iid=_dec_int(_get(data, 'externalIid')),
            external_url=_dec_string(_get(data, 'externalUrl')),
            external_state=_dec_string(_get(data, 'externalState')),
            external_type=_dec_string(_get(data, 'externalType')),
            synced_at=_parse_time(_get(data, 'syncedAt')),
            imported=_dec_bool(_get(data, 'imported')),
        )
        return obj


@dataclass
class GateFinding:
    severity: str = ""
    title: str = ""
    evidence: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.severity != "": out['severity'] = self.severity
        out['title'] = self.title
        if self.evidence != "": out['evidence'] = self.evidence
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GateFinding:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GateFinding")
        obj = cls(
            severity=_dec_string(_get(data, 'severity')),
            title=_dec_string(_get(data, 'title')),
            evidence=_dec_string(_get(data, 'evidence')),
        )
        return obj


@dataclass
class GateResult:
    decision: str = ""
    reason: str = ""
    action_required: str = ""
    summary: str = ""
    findings: list[GateFinding] = field(default_factory=list)
    route: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['decision'] = self.decision
        out['reason'] = self.reason
        if self.action_required != "": out['actionRequired'] = self.action_required
        if self.summary != "": out['summary'] = self.summary
        if self.findings: out['findings'] = _wire_struct_list(self.findings)
        if len(self.route) > 0: out['route'] = list(self.route)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GateResult:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GateResult")
        obj = cls(
            decision=_dec_string(_get(data, 'decision')),
            reason=_dec_string(_get(data, 'reason')),
            action_required=_dec_string(_get(data, 'actionRequired')),
            summary=_dec_string(_get(data, 'summary')),
            findings=[_dec_struct(GateFinding, x) for x in _dec_list(_get(data, 'findings'))],
            route=_dec_route_values(_get(data, 'route')),
        )
        return obj


@dataclass
class GitHTTPCredential:
    id: str = ""
    name: str = ""
    platform: str = ""
    host: str = ""
    username: str = ""
    managed: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['platform'] = self.platform
        out['host'] = self.host
        if self.username != "": out['username'] = self.username
        if self.managed: out['managed'] = self.managed
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GitHTTPCredential:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GitHTTPCredential")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            platform=_dec_string(_get(data, 'platform')),
            host=_dec_string(_get(data, 'host')),
            username=_dec_string(_get(data, 'username')),
            managed=_dec_bool(_get(data, 'managed')),
        )
        return obj


@dataclass
class GitHTTPCredentialSecret:
    id: str = ""
    name: str = ""
    platform: str = ""
    host: str = ""
    username: str = ""
    managed: bool = False
    token: str = ""
    expires_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['platform'] = self.platform
        out['host'] = self.host
        if self.username != "": out['username'] = self.username
        if self.managed: out['managed'] = self.managed
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GitHTTPCredentialSecret:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GitHTTPCredentialSecret")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            platform=_dec_string(_get(data, 'platform')),
            host=_dec_string(_get(data, 'host')),
            username=_dec_string(_get(data, 'username')),
            managed=_dec_bool(_get(data, 'managed')),
        )
        return obj


@dataclass
class GitHTTPEndpoint:
    scheme: str = ""
    authority: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Scheme'] = self.scheme
        out['Authority'] = self.authority
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GitHTTPEndpoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GitHTTPEndpoint")
        obj = cls(
            scheme=_dec_string(_get(data, 'Scheme')),
            authority=_dec_string(_get(data, 'Authority')),
        )
        return obj


@dataclass
class GitHTTPExecutionCredential:
    id: str = ""
    name: str = ""
    platform: str = ""
    host: str = ""
    username: str = ""
    managed: bool = False
    token: str = ""
    expires_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['platform'] = self.platform
        out['host'] = self.host
        if self.username != "": out['username'] = self.username
        if self.managed: out['managed'] = self.managed
        out['token'] = self.token
        out['expiresAt'] = _wire_time(self.expires_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GitHTTPExecutionCredential:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GitHTTPExecutionCredential")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            platform=_dec_string(_get(data, 'platform')),
            host=_dec_string(_get(data, 'host')),
            username=_dec_string(_get(data, 'username')),
            managed=_dec_bool(_get(data, 'managed')),
            token=_dec_string(_get(data, 'token')),
            expires_at=_parse_time(_get(data, 'expiresAt')),
        )
        return obj


@dataclass
class GitSSHKey:
    id: str = ""
    name: str = ""
    host: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['host'] = self.host
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GitSSHKey:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GitSSHKey")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            host=_dec_string(_get(data, 'host')),
        )
        return obj


@dataclass
class GitSSHKnownHosts:
    entries: str = ""
    read_failed: bool = False
    too_large: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.entries != "": out['entries'] = self.entries
        if self.read_failed: out['readFailed'] = self.read_failed
        if self.too_large: out['tooLarge'] = self.too_large
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GitSSHKnownHosts:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GitSSHKnownHosts")
        obj = cls(
            entries=_dec_string(_get(data, 'entries')),
            read_failed=_dec_bool(_get(data, 'readFailed')),
            too_large=_dec_bool(_get(data, 'tooLarge')),
        )
        return obj


@dataclass
class GongfengMRRef:
    project: str = ""
    iid: int = 0
    url: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Project'] = self.project
        out['IID'] = self.iid
        out['URL'] = self.url
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GongfengMRRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GongfengMRRef")
        obj = cls(
            project=_dec_string(_get(data, 'Project')),
            iid=_dec_int(_get(data, 'IID')),
            url=_dec_string(_get(data, 'URL')),
        )
        return obj


@dataclass
class GongfengRepoInfo:
    project: str = ""
    name: str = ""
    web_url: str = ""
    clone_url: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Project'] = self.project
        out['Name'] = self.name
        out['WebURL'] = self.web_url
        out['CloneURL'] = self.clone_url
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GongfengRepoInfo:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GongfengRepoInfo")
        obj = cls(
            project=_dec_string(_get(data, 'Project')),
            name=_dec_string(_get(data, 'Name')),
            web_url=_dec_string(_get(data, 'WebURL')),
            clone_url=_dec_string(_get(data, 'CloneURL')),
        )
        return obj


@dataclass
class GroupCompletion:
    id: str = ""
    actor_id: int = 0
    reason: str = ""
    source_session_id: str = ""
    source_generation_id: str = ""
    source_message_index: int = 0
    source_history_revision: int = 0
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['actorId'] = self.actor_id
        out['reason'] = self.reason
        if self.source_session_id != "": out['sourceSessionId'] = self.source_session_id
        if self.source_generation_id != "": out['sourceGenerationId'] = self.source_generation_id
        out['sourceMessageIndex'] = self.source_message_index
        out['sourceHistoryRevision'] = self.source_history_revision
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GroupCompletion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GroupCompletion")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            actor_id=_dec_int(_get(data, 'actorId')),
            reason=_dec_string(_get(data, 'reason')),
            source_session_id=_dec_string(_get(data, 'sourceSessionId')),
            source_generation_id=_dec_string(_get(data, 'sourceGenerationId')),
            source_message_index=_dec_int(_get(data, 'sourceMessageIndex')),
            source_history_revision=_dec_int(_get(data, 'sourceHistoryRevision')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class GroupPlanItem:
    id: str = ""
    title: str = ""
    detail: str = ""
    owner: str = ""
    status: str = ""
    note: str = ""
    node_id: str = ""
    revision: int = 0
    updated_by: str = ""
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['title'] = self.title
        if self.detail != "": out['detail'] = self.detail
        if self.owner != "": out['owner'] = self.owner
        out['status'] = self.status
        if self.note != "": out['note'] = self.note
        if self.node_id != "": out['nodeId'] = self.node_id
        out['revision'] = self.revision
        if self.updated_by != "": out['updatedBy'] = self.updated_by
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GroupPlanItem:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GroupPlanItem")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            title=_dec_string(_get(data, 'title')),
            detail=_dec_string(_get(data, 'detail')),
            owner=_dec_string(_get(data, 'owner')),
            status=_dec_string(_get(data, 'status')),
            note=_dec_string(_get(data, 'note')),
            node_id=_dec_string(_get(data, 'nodeId')),
            revision=_dec_int(_get(data, 'revision')),
            updated_by=_dec_string(_get(data, 'updatedBy')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class GroupSOPHandoff:
    id: str = ""
    node_id: str = ""
    summary_path: str = ""
    transcript_path: str = ""
    summary_artifact_id: str = ""
    transcript_artifact_id: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['nodeId'] = self.node_id
        out['summaryPath'] = self.summary_path
        out['transcriptPath'] = self.transcript_path
        out['summaryArtifactId'] = self.summary_artifact_id
        out['transcriptArtifactId'] = self.transcript_artifact_id
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GroupSOPHandoff:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GroupSOPHandoff")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            node_id=_dec_string(_get(data, 'nodeId')),
            summary_path=_dec_string(_get(data, 'summaryPath')),
            transcript_path=_dec_string(_get(data, 'transcriptPath')),
            summary_artifact_id=_dec_string(_get(data, 'summaryArtifactId')),
            transcript_artifact_id=_dec_string(_get(data, 'transcriptArtifactId')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0
    cost_usd: float = 0
    reasoning_tokens: int = 0
    context_window: int = 0
    cost_status: str = ""
    cost_pricing_version: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        out['totalTokens'] = self.total_tokens
        out['costUsd'] = self.cost_usd
        if self.reasoning_tokens != 0: out['reasoningTokens'] = self.reasoning_tokens
        if self.context_window != 0: out['contextWindow'] = self.context_window
        if self.cost_status != "": out['costStatus'] = self.cost_status
        if self.cost_pricing_version != "": out['costPricingVersion'] = self.cost_pricing_version
        return out

    @classmethod
    def from_wire(cls, data: Any) -> TokenUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type TokenUsage")
        obj = cls(
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            total_tokens=_dec_int(_get(data, 'totalTokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            reasoning_tokens=_dec_int(_get(data, 'reasoningTokens')),
            context_window=_dec_int(_get(data, 'contextWindow')),
            cost_status=_dec_string(_get(data, 'costStatus')),
            cost_pricing_version=_dec_string(_get(data, 'costPricingVersion')),
        )
        return obj


@dataclass
class NodeRun:
    knowledge_reads: list[KnowledgeRead] = field(default_factory=list)
    node_id: str = ""
    status: str = ""
    attempt: int = 0
    rework_count: int = 0
    sandbox_id: str = ""
    output: str = ""
    output_tail: str = ""
    error: str = ""
    recovery_state: str = ""
    failure_kind: str = ""
    approvers: NodeApprovers | None = None
    provider: str = ""
    model: str = ""
    session_id: str = ""
    resume_session_id: str = ""
    activity: str = ""
    feedback: str = ""
    usage: TokenUsage = field(default_factory=TokenUsage)
    usage_session_id: str = ""
    usage_cursor: TokenUsage = field(default_factory=TokenUsage)
    tool_calls: int = 0
    gate_result: GateResult | None = None
    route_decision: RouteDecision | None = None
    skip_reason: str = ""
    child_run_id: str = ""
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    legacy_routing_replay: bool = False
    usage_stream_cursors: dict[str, TokenUsage] = field(default_factory=dict)
    usage_pending: dict[str, TokenUsage] = field(default_factory=dict)
    interrupt_retries: int = 0
    next_retry_at: dt.datetime | None = None
    interrupt_error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.knowledge_reads: out['knowledgeReads'] = _wire_struct_list(self.knowledge_reads)
        out['nodeId'] = self.node_id
        out['status'] = self.status
        out['attempt'] = self.attempt
        out['reworkCount'] = self.rework_count
        if self.sandbox_id != "": out['sandboxId'] = self.sandbox_id
        if self.output != "": out['output'] = self.output
        if self.output_tail != "": out['outputTail'] = self.output_tail
        if self.error != "": out['error'] = self.error
        if self.recovery_state != "": out['recoveryState'] = self.recovery_state
        if self.failure_kind != "": out['failureKind'] = self.failure_kind
        if self.approvers is not None: out['approvers'] = (self.approvers.to_wire() if self.approvers is not None else None)
        if self.provider != "": out['provider'] = self.provider
        if self.model != "": out['model'] = self.model
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.resume_session_id != "": out['resumeSessionId'] = self.resume_session_id
        if self.activity != "": out['activity'] = self.activity
        if self.feedback != "": out['feedback'] = self.feedback
        out['usage'] = _wire_struct(self.usage)
        if self.usage_session_id != "": out['usageSessionId'] = self.usage_session_id
        out['usageCursor'] = _wire_struct(self.usage_cursor)
        out['toolCalls'] = self.tool_calls
        if self.gate_result is not None: out['gateResult'] = (self.gate_result.to_wire() if self.gate_result is not None else None)
        if self.route_decision is not None: out['routeDecision'] = (self.route_decision.to_wire() if self.route_decision is not None else None)
        if self.skip_reason != "": out['skipReason'] = self.skip_reason
        if self.child_run_id != "": out['childRunId'] = self.child_run_id
        if self.started_at is not None and self.started_at.year > 1: out['startedAt'] = _wire_time(self.started_at)
        if self.finished_at is not None and self.finished_at.year > 1: out['finishedAt'] = _wire_time(self.finished_at)
        if self.legacy_routing_replay: out['legacyRoutingReplay'] = self.legacy_routing_replay
        if self.usage_stream_cursors: out['usageStreamCursors'] = ({k: _wire_struct(vs) for k, vs in self.usage_stream_cursors.items()} if self.usage_stream_cursors is not None else None)
        if self.usage_pending: out['usagePending'] = ({k: _wire_struct(vs) for k, vs in self.usage_pending.items()} if self.usage_pending is not None else None)
        if self.interrupt_retries != 0: out['interruptRetries'] = self.interrupt_retries
        if self.next_retry_at is not None: out['nextRetryAt'] = _wire_time_opt(self.next_retry_at)
        if self.interrupt_error != "": out['interruptError'] = self.interrupt_error
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NodeRun:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NodeRun")
        obj = cls(
            knowledge_reads=[_dec_struct(KnowledgeRead, x) for x in _dec_list(_get(data, 'knowledgeReads'))],
            node_id=_dec_string(_get(data, 'nodeId')),
            status=_dec_string(_get(data, 'status')),
            attempt=_dec_int(_get(data, 'attempt')),
            rework_count=_dec_int(_get(data, 'reworkCount')),
            sandbox_id=_dec_string(_get(data, 'sandboxId')),
            output=_dec_string(_get(data, 'output')),
            output_tail=_dec_string(_get(data, 'outputTail')),
            error=_dec_string(_get(data, 'error')),
            recovery_state=_dec_string(_get(data, 'recoveryState')),
            failure_kind=_dec_string(_get(data, 'failureKind')),
            approvers=_dec_opt_struct(NodeApprovers, _get(data, 'approvers')),
            provider=_dec_string(_get(data, 'provider')),
            model=_dec_string(_get(data, 'model')),
            session_id=_dec_string(_get(data, 'sessionId')),
            resume_session_id=_dec_string(_get(data, 'resumeSessionId')),
            activity=_dec_string(_get(data, 'activity')),
            feedback=_dec_string(_get(data, 'feedback')),
            usage=_dec_struct(TokenUsage, _get(data, 'usage')),
            usage_session_id=_dec_string(_get(data, 'usageSessionId')),
            usage_cursor=_dec_struct(TokenUsage, _get(data, 'usageCursor')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            gate_result=_dec_opt_struct(GateResult, _get(data, 'gateResult')),
            route_decision=_dec_opt_struct(RouteDecision, _get(data, 'routeDecision')),
            skip_reason=_dec_string(_get(data, 'skipReason')),
            child_run_id=_dec_string(_get(data, 'childRunId')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            legacy_routing_replay=_dec_bool(_get(data, 'legacyRoutingReplay')),
            usage_stream_cursors=_dec_struct_map(TokenUsage, _get(data, 'usageStreamCursors')),
            usage_pending=_dec_struct_map(TokenUsage, _get(data, 'usagePending')),
            interrupt_retries=_dec_int(_get(data, 'interruptRetries')),
            next_retry_at=_parse_time(_get(data, 'nextRetryAt')),
            interrupt_error=_dec_string(_get(data, 'interruptError')),
        )
        return obj


@dataclass
class Position:
    x: float = 0
    y: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['x'] = self.x
        out['y'] = self.y
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Position:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Position")
        obj = cls(
            x=_dec_float(_get(data, 'x')),
            y=_dec_float(_get(data, 'y')),
        )
        return obj


@dataclass
class WorkflowNode:
    knowledge_refs: list[KnowledgeRef] = field(default_factory=list)
    task_prompt: str = ""
    approvers: NodeApprovers | None = None
    node_prompt: str = ""
    requested_by: str = ""
    request_id: str = ""
    claimed_files: list[str] = field(default_factory=list)
    plan_item_id: str = ""
    id: str = ""
    name: str = ""
    type: str = ""
    metric_stage: str = ""
    agent_id: str = ""
    executor_id: str = ""
    execution_runner_id: str = ""
    sop_workflow_id: str = ""
    run_on_workspace_rebuild: bool = False
    script_language: str = ""
    script: str = ""
    credential_env: dict[str, str] = field(default_factory=dict)
    execution_scope: str = ""
    command: str = ""
    artifact_outputs: list[ArtifactContract] = field(default_factory=list)
    join_rule: str = ""
    default_target: str = ""
    reject_to: str = ""
    on_failure: str = ""
    retry_strategy: str = ""
    carry_over: list[str] = field(default_factory=list)
    max_attempts: int = 0
    max_reworks: int = 0
    notifications: list[NotificationBinding] = field(default_factory=list)
    notification_mentions: BotMentions | None = None
    position: Position = field(default_factory=Position)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.knowledge_refs: out['knowledgeRefs'] = _wire_struct_list(self.knowledge_refs)
        if self.task_prompt != "": out['taskPrompt'] = self.task_prompt
        if self.approvers is not None: out['approvers'] = (self.approvers.to_wire() if self.approvers is not None else None)
        if self.node_prompt != "": out['nodePrompt'] = self.node_prompt
        if self.requested_by != "": out['requestedBy'] = self.requested_by
        if self.request_id != "": out['requestId'] = self.request_id
        if self.claimed_files: out['claimedFiles'] = list(self.claimed_files)
        if self.plan_item_id != "": out['planItemId'] = self.plan_item_id
        out['id'] = self.id
        out['name'] = self.name
        out['type'] = self.type
        if self.metric_stage != "": out['metricStage'] = self.metric_stage
        if self.agent_id != "": out['agentId'] = self.agent_id
        if self.executor_id != "": out['executorId'] = self.executor_id
        if self.execution_runner_id != "": out['executionRunnerId'] = self.execution_runner_id
        if self.sop_workflow_id != "": out['sopWorkflowId'] = self.sop_workflow_id
        if self.run_on_workspace_rebuild: out['runOnWorkspaceRebuild'] = self.run_on_workspace_rebuild
        if self.script_language != "": out['scriptLanguage'] = self.script_language
        if self.script != "": out['script'] = self.script
        if self.credential_env: out['credentialEnv'] = (dict(self.credential_env) if self.credential_env is not None else None)
        if self.execution_scope != "": out['executionScope'] = self.execution_scope
        if self.command != "": out['command'] = self.command
        if self.artifact_outputs: out['artifactOutputs'] = _wire_struct_list(self.artifact_outputs)
        if self.join_rule != "": out['joinRule'] = self.join_rule
        if self.default_target != "": out['defaultTarget'] = self.default_target
        if self.reject_to != "": out['rejectTo'] = self.reject_to
        if self.on_failure != "": out['onFailure'] = self.on_failure
        if self.retry_strategy != "": out['retryStrategy'] = self.retry_strategy
        if self.carry_over: out['carryOver'] = list(self.carry_over)
        out['maxAttempts'] = self.max_attempts
        out['maxReworks'] = self.max_reworks
        if self.notifications: out['notifications'] = _wire_struct_list(self.notifications)
        if self.notification_mentions is not None: out['notificationMentions'] = (self.notification_mentions.to_wire() if self.notification_mentions is not None else None)
        out['position'] = _wire_struct(self.position)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowNode:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowNode")
        obj = cls(
            knowledge_refs=[_dec_struct(KnowledgeRef, x) for x in _dec_list(_get(data, 'knowledgeRefs'))],
            task_prompt=_dec_string(_get(data, 'taskPrompt')),
            approvers=_dec_opt_struct(NodeApprovers, _get(data, 'approvers')),
            node_prompt=_dec_string(_get(data, 'nodePrompt')),
            requested_by=_dec_string(_get(data, 'requestedBy')),
            request_id=_dec_string(_get(data, 'requestId')),
            claimed_files=_dec_str_list(_get(data, 'claimedFiles')),
            plan_item_id=_dec_string(_get(data, 'planItemId')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            type=_dec_string(_get(data, 'type')),
            metric_stage=_dec_string(_get(data, 'metricStage')),
            agent_id=_dec_string(_get(data, 'agentId')),
            executor_id=_dec_string(_get(data, 'executorId')),
            execution_runner_id=_dec_string(_get(data, 'executionRunnerId')),
            sop_workflow_id=_dec_string(_get(data, 'sopWorkflowId')),
            run_on_workspace_rebuild=_dec_bool(_get(data, 'runOnWorkspaceRebuild')),
            script_language=_dec_string(_get(data, 'scriptLanguage')),
            script=_dec_string(_get(data, 'script')),
            credential_env=_dec_str_map(_get(data, 'credentialEnv')),
            execution_scope=_dec_string(_get(data, 'executionScope')),
            command=_dec_string(_get(data, 'command')),
            artifact_outputs=[_dec_struct(ArtifactContract, x) for x in _dec_list(_get(data, 'artifactOutputs'))],
            join_rule=_dec_string(_get(data, 'joinRule')),
            default_target=_dec_string(_get(data, 'defaultTarget')),
            reject_to=_dec_string(_get(data, 'rejectTo')),
            on_failure=_dec_string(_get(data, 'onFailure')),
            retry_strategy=_dec_string(_get(data, 'retryStrategy')),
            carry_over=_dec_str_list(_get(data, 'carryOver')),
            max_attempts=_dec_int(_get(data, 'maxAttempts')),
            max_reworks=_dec_int(_get(data, 'maxReworks')),
            notifications=[_dec_struct(NotificationBinding, x) for x in _dec_list(_get(data, 'notifications'))],
            notification_mentions=_dec_opt_struct(BotMentions, _get(data, 'notificationMentions')),
            position=_dec_struct(Position, _get(data, 'position')),
        )
        return obj


@dataclass
class GroupTaskHistory:
    node: WorkflowNode = field(default_factory=WorkflowNode)
    state: NodeRun = field(default_factory=NodeRun)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['node'] = _wire_struct(self.node)
        out['state'] = _wire_struct(self.state)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> GroupTaskHistory:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type GroupTaskHistory")
        obj = cls(
            node=_dec_struct(WorkflowNode, _get(data, 'node')),
            state=_dec_struct(NodeRun, _get(data, 'state')),
        )
        return obj


@dataclass
class HumanDecision:
    expected: NodeDecisionExpectation | None = None
    node_id: str = ""
    reason: str = ""
    context: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.expected is not None: out['expected'] = (self.expected.to_wire() if self.expected is not None else None)
        out['nodeId'] = self.node_id
        if self.reason != "": out['reason'] = self.reason
        if self.context != "": out['context'] = self.context
        return out

    @classmethod
    def from_wire(cls, data: Any) -> HumanDecision:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type HumanDecision")
        obj = cls(
            expected=_dec_opt_struct(NodeDecisionExpectation, _get(data, 'expected')),
            node_id=_dec_string(_get(data, 'nodeId')),
            reason=_dec_string(_get(data, 'reason')),
            context=_dec_string(_get(data, 'context')),
        )
        return obj


@dataclass
class HumanInterventionPoint:
    id: str = ""
    name: str = ""
    stage: str = ""
    required: bool = False
    instructions: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['stage'] = self.stage
        out['required'] = self.required
        if self.instructions != "": out['instructions'] = self.instructions
        return out

    @classmethod
    def from_wire(cls, data: Any) -> HumanInterventionPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type HumanInterventionPoint")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            stage=_dec_string(_get(data, 'stage')),
            required=_dec_bool(_get(data, 'required')),
            instructions=_dec_string(_get(data, 'instructions')),
        )
        return obj


@dataclass
class InsightWorkflow:
    id: str = ""
    name: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        return out

    @classmethod
    def from_wire(cls, data: Any) -> InsightWorkflow:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type InsightWorkflow")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
        )
        return obj


@dataclass
class InsightExecution:
    id: str = ""
    type: str = ""
    external_execution_id: str = ""
    workflow: InsightWorkflow = field(default_factory=InsightWorkflow)
    external_user_id: str = ""
    url: str = ""
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    execution_duration_ms: int | None = None
    status: str = ""
    usage: list[InsightUsage] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['type'] = self.type
        out['externalExecutionId'] = self.external_execution_id
        out['workflow'] = _wire_struct(self.workflow)
        if self.external_user_id != "": out['externalUserId'] = self.external_user_id
        if self.url != "": out['url'] = self.url
        out['startedAt'] = _wire_time(self.started_at)
        out['finishedAt'] = _wire_time(self.finished_at)
        if self.execution_duration_ms is not None: out['executionDurationMs'] = self.execution_duration_ms
        out['status'] = self.status
        out['usage'] = _wire_struct_list(self.usage)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> InsightExecution:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type InsightExecution")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            type=_dec_string(_get(data, 'type')),
            external_execution_id=_dec_string(_get(data, 'externalExecutionId')),
            workflow=_dec_struct(InsightWorkflow, _get(data, 'workflow')),
            external_user_id=_dec_string(_get(data, 'externalUserId')),
            url=_dec_string(_get(data, 'url')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            execution_duration_ms=_dec_opt_int(_get(data, 'executionDurationMs')),
            status=_dec_string(_get(data, 'status')),
            usage=[_dec_struct(InsightUsage, x) for x in _dec_list(_get(data, 'usage'))],
        )
        return obj


@dataclass
class InsightSource:
    id: str = ""
    project_id: str = ""
    name: str = ""
    user_mappings: dict[str, int] = field(default_factory=dict)
    token_prefix: str = ""
    created_at: dt.datetime | None = None
    expires_at: dt.datetime | None = None
    revoked_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['name'] = self.name
        out['userMappings'] = (dict(self.user_mappings) if self.user_mappings is not None else None)
        out['tokenPrefix'] = self.token_prefix
        out['createdAt'] = _wire_time(self.created_at)
        out['expiresAt'] = _wire_time(self.expires_at)
        if self.revoked_at is not None: out['revokedAt'] = _wire_time_opt(self.revoked_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> InsightSource:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type InsightSource")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            name=_dec_string(_get(data, 'name')),
            user_mappings=_dec_int_map(_get(data, 'userMappings')),
            token_prefix=_dec_string(_get(data, 'tokenPrefix')),
            created_at=_parse_time(_get(data, 'createdAt')),
            expires_at=_parse_time(_get(data, 'expiresAt')),
            revoked_at=_parse_time(_get(data, 'revokedAt')),
        )
        return obj


@dataclass
class InsightUsage:
    provider: str = ""
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    reasoning_tokens: int = 0
    cost_usd: float | None = None
    cost_status: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['provider'] = self.provider
        out['model'] = self.model
        out['inputTokens'] = self.input_tokens
        out['outputTokens'] = self.output_tokens
        out['cacheReadTokens'] = self.cache_read_tokens
        out['cacheWriteTokens'] = self.cache_write_tokens
        out['reasoningTokens'] = self.reasoning_tokens
        out['costUsd'] = self.cost_usd
        out['costStatus'] = self.cost_status
        return out

    @classmethod
    def from_wire(cls, data: Any) -> InsightUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type InsightUsage")
        obj = cls(
            provider=_dec_string(_get(data, 'provider')),
            model=_dec_string(_get(data, 'model')),
            input_tokens=_dec_int(_get(data, 'inputTokens')),
            output_tokens=_dec_int(_get(data, 'outputTokens')),
            cache_read_tokens=_dec_int(_get(data, 'cacheReadTokens')),
            cache_write_tokens=_dec_int(_get(data, 'cacheWriteTokens')),
            reasoning_tokens=_dec_int(_get(data, 'reasoningTokens')),
            cost_usd=_dec_opt_float(_get(data, 'costUsd')),
            cost_status=_dec_string(_get(data, 'costStatus')),
        )
        return obj


@dataclass
class Issue:
    id: str = ""
    project_id: str = ""
    number: int = 0
    title: str = ""
    description: str = ""
    status: str = ""
    close_source: str = ""
    priority: str = ""
    assignee_type: str = ""
    assignee_id: str = ""
    assignee_user_id: int = 0
    workflow_id: str = ""
    playbook_id: str = ""
    sop_bindings: list[IssueSOPBinding] | None = None
    sop_mode: str = ""
    repository_id: str = ""
    repository_ids: list[str] = field(default_factory=list)
    base_branch: str = ""
    repository_branches: dict[str, str] | None = None
    execution_runner_id: str = ""
    latest_task_id: str = ""
    automation_state: str = ""
    delivery_state: str = ""
    delivery_mrurl: str = ""
    delivery_mr_state: str = ""
    delivery_mrs: list[DeliveryMR] = field(default_factory=list)
    delivery_updated_at: dt.datetime | None = None
    kind: str = ""
    clarification: ClarificationAssessment = field(default_factory=ClarificationAssessment)
    source: str = ""
    tapd_id: str = ""
    external_ref: ExternalRef | None = None
    parent_id: str = ""
    depends_on: list[str] = field(default_factory=list)
    auto_dispatch: bool = False
    conversation_session_id: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    completed_at: dt.datetime | None = None
    operations: list[IssueOperation] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['number'] = self.number
        out['title'] = self.title
        out['description'] = self.description
        out['status'] = self.status
        if self.close_source != "": out['closeSource'] = self.close_source
        out['priority'] = self.priority
        if self.assignee_type != "": out['assigneeType'] = self.assignee_type
        if self.assignee_id != "": out['assigneeId'] = self.assignee_id
        if self.assignee_user_id != 0: out['assigneeUserId'] = self.assignee_user_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.playbook_id != "": out['playbookId'] = self.playbook_id
        if self.sop_bindings: out['sopBindings'] = _wire_struct_list(self.sop_bindings)
        if self.sop_mode != "": out['sopMode'] = self.sop_mode
        if self.repository_id != "": out['repositoryId'] = self.repository_id
        if self.repository_ids: out['repositoryIds'] = list(self.repository_ids)
        if self.base_branch != "": out['baseBranch'] = self.base_branch
        if self.repository_branches: out['repositoryBranches'] = (dict(self.repository_branches) if self.repository_branches is not None else None)
        if self.execution_runner_id != "": out['executionRunnerId'] = self.execution_runner_id
        if self.latest_task_id != "": out['latestTaskId'] = self.latest_task_id
        if self.automation_state != "": out['automationState'] = self.automation_state
        if self.delivery_state != "": out['deliveryState'] = self.delivery_state
        if self.delivery_mrurl != "": out['deliveryMrUrl'] = self.delivery_mrurl
        if self.delivery_mr_state != "": out['deliveryMrState'] = self.delivery_mr_state
        if self.delivery_mrs: out['deliveryMrs'] = _wire_struct_list(self.delivery_mrs)
        out['deliveryUpdatedAt'] = _wire_time(self.delivery_updated_at)
        if self.kind != "": out['kind'] = self.kind
        out['clarification'] = _wire_struct(self.clarification)
        if self.source != "": out['source'] = self.source
        if self.tapd_id != "": out['tapdId'] = self.tapd_id
        if self.external_ref is not None: out['externalRef'] = (self.external_ref.to_wire() if self.external_ref is not None else None)
        if self.parent_id != "": out['parentId'] = self.parent_id
        if self.depends_on: out['dependsOn'] = list(self.depends_on)
        if self.auto_dispatch: out['autoDispatch'] = self.auto_dispatch
        if self.conversation_session_id != "": out['conversationSessionId'] = self.conversation_session_id
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        out['completedAt'] = _wire_time(self.completed_at)
        if self.operations: out['operations'] = _wire_struct_list(self.operations)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Issue:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Issue")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            number=_dec_int(_get(data, 'number')),
            title=_dec_string(_get(data, 'title')),
            description=_dec_string(_get(data, 'description')),
            status=_dec_string(_get(data, 'status')),
            close_source=_dec_string(_get(data, 'closeSource')),
            priority=_dec_string(_get(data, 'priority')),
            assignee_type=_dec_string(_get(data, 'assigneeType')),
            assignee_id=_dec_string(_get(data, 'assigneeId')),
            assignee_user_id=_dec_int(_get(data, 'assigneeUserId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            playbook_id=_dec_string(_get(data, 'playbookId')),
            sop_bindings=_dec_opt_struct_list(IssueSOPBinding, _get(data, 'sopBindings')),
            sop_mode=_dec_string(_get(data, 'sopMode')),
            repository_id=_dec_string(_get(data, 'repositoryId')),
            repository_ids=_dec_str_list(_get(data, 'repositoryIds')),
            base_branch=_dec_string(_get(data, 'baseBranch')),
            repository_branches=_dec_opt_str_map(_get(data, 'repositoryBranches')),
            execution_runner_id=_dec_string(_get(data, 'executionRunnerId')),
            latest_task_id=_dec_string(_get(data, 'latestTaskId')),
            automation_state=_dec_string(_get(data, 'automationState')),
            delivery_state=_dec_string(_get(data, 'deliveryState')),
            delivery_mrurl=_dec_string(_get(data, 'deliveryMrUrl')),
            delivery_mr_state=_dec_string(_get(data, 'deliveryMrState')),
            delivery_mrs=[_dec_struct(DeliveryMR, x) for x in _dec_list(_get(data, 'deliveryMrs'))],
            delivery_updated_at=_parse_time(_get(data, 'deliveryUpdatedAt')),
            kind=_dec_string(_get(data, 'kind')),
            clarification=_dec_struct(ClarificationAssessment, _get(data, 'clarification')),
            source=_dec_string(_get(data, 'source')),
            tapd_id=_dec_string(_get(data, 'tapdId')),
            external_ref=_dec_opt_struct(ExternalRef, _get(data, 'externalRef')),
            parent_id=_dec_string(_get(data, 'parentId')),
            depends_on=_dec_str_list(_get(data, 'dependsOn')),
            auto_dispatch=_dec_bool(_get(data, 'autoDispatch')),
            conversation_session_id=_dec_string(_get(data, 'conversationSessionId')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            completed_at=_parse_time(_get(data, 'completedAt')),
            operations=[_dec_struct(IssueOperation, x) for x in _dec_list(_get(data, 'operations'))],
        )
        return obj


@dataclass
class IssueComment:
    id: str = ""
    issue_id: str = ""
    author_type: str = ""
    author_id: str = ""
    body: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['issueId'] = self.issue_id
        out['authorType'] = self.author_type
        out['authorId'] = self.author_id
        out['body'] = self.body
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> IssueComment:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type IssueComment")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            issue_id=_dec_string(_get(data, 'issueId')),
            author_type=_dec_string(_get(data, 'authorType')),
            author_id=_dec_string(_get(data, 'authorId')),
            body=_dec_string(_get(data, 'body')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class IssueFieldChange:
    field: str = ""
    before: str = ""
    after: str = ""
    truncated: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['field'] = self.field
        out['before'] = self.before
        out['after'] = self.after
        if self.truncated: out['truncated'] = self.truncated
        return out

    @classmethod
    def from_wire(cls, data: Any) -> IssueFieldChange:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type IssueFieldChange")
        obj = cls(
            field=_dec_string(_get(data, 'field')),
            before=_dec_string(_get(data, 'before')),
            after=_dec_string(_get(data, 'after')),
            truncated=_dec_bool(_get(data, 'truncated')),
        )
        return obj


@dataclass
class IssueOperation:
    at: dt.datetime | None = None
    actor: str = ""
    actor_user_id: int = 0
    actor_channel: str = ""
    actor_sender: str = ""
    actor_sender_name: str = ""
    action: str = ""
    detail: str = ""
    changes: list[IssueFieldChange] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['at'] = _wire_time(self.at)
        if self.actor != "": out['actor'] = self.actor
        if self.actor_user_id != 0: out['actorUserId'] = self.actor_user_id
        if self.actor_channel != "": out['actorChannel'] = self.actor_channel
        if self.actor_sender != "": out['actorSender'] = self.actor_sender
        if self.actor_sender_name != "": out['actorSenderName'] = self.actor_sender_name
        out['action'] = self.action
        if self.detail != "": out['detail'] = self.detail
        if self.changes: out['changes'] = _wire_struct_list(self.changes)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> IssueOperation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type IssueOperation")
        obj = cls(
            at=_parse_time(_get(data, 'at')),
            actor=_dec_string(_get(data, 'actor')),
            actor_user_id=_dec_int(_get(data, 'actorUserId')),
            actor_channel=_dec_string(_get(data, 'actorChannel')),
            actor_sender=_dec_string(_get(data, 'actorSender')),
            actor_sender_name=_dec_string(_get(data, 'actorSenderName')),
            action=_dec_string(_get(data, 'action')),
            detail=_dec_string(_get(data, 'detail')),
            changes=[_dec_struct(IssueFieldChange, x) for x in _dec_list(_get(data, 'changes'))],
        )
        return obj


@dataclass
class IssuePrerequisite:
    id: str = ""
    number: int = 0
    title: str = ""
    status: str = ""
    relation: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['number'] = self.number
        out['title'] = self.title
        out['status'] = self.status
        out['relation'] = self.relation
        return out

    @classmethod
    def from_wire(cls, data: Any) -> IssuePrerequisite:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type IssuePrerequisite")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            number=_dec_int(_get(data, 'number')),
            title=_dec_string(_get(data, 'title')),
            status=_dec_string(_get(data, 'status')),
            relation=_dec_string(_get(data, 'relation')),
        )
        return obj


@dataclass
class IssueSOPBinding:
    id: str = ""
    workflow_id: str = ""
    order: int = 0
    assignee_user_id: int = 0
    depends_on: list[str] = field(default_factory=list)
    handoff: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.id != "": out['id'] = self.id
        out['workflowId'] = self.workflow_id
        out['order'] = self.order
        if self.assignee_user_id != 0: out['assigneeUserId'] = self.assignee_user_id
        if self.depends_on: out['dependsOn'] = list(self.depends_on)
        if self.handoff: out['handoff'] = list(self.handoff)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> IssueSOPBinding:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type IssueSOPBinding")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            order=_dec_int(_get(data, 'order')),
            assignee_user_id=_dec_int(_get(data, 'assigneeUserId')),
            depends_on=_dec_str_list(_get(data, 'dependsOn')),
            handoff=_dec_str_list(_get(data, 'handoff')),
        )
        return obj


@dataclass
class KnowledgeCandidate:
    artifact: Artifact = field(default_factory=Artifact)
    project_id: str = ""
    issue_id: str = ""
    workflow_id: str = ""
    run_status: str = ""
    submission_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['artifact'] = _wire_struct(self.artifact)
        if self.project_id != "": out['projectId'] = self.project_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.run_status != "": out['runStatus'] = self.run_status
        if self.submission_id != "": out['submissionId'] = self.submission_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeCandidate:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeCandidate")
        obj = cls(
            artifact=_dec_struct(Artifact, _get(data, 'artifact')),
            project_id=_dec_string(_get(data, 'projectId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            run_status=_dec_string(_get(data, 'runStatus')),
            submission_id=_dec_string(_get(data, 'submissionId')),
        )
        return obj


@dataclass
class KnowledgeCitationSource:
    label: str = ""
    content: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Label'] = self.label
        out['Content'] = self.content
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeCitationSource:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeCitationSource")
        obj = cls(
            label=_dec_string(_get(data, 'Label')),
            content=_dec_string(_get(data, 'Content')),
        )
        return obj


@dataclass
class KnowledgeCitedDocMark:
    read_id: str = ""
    connector_id: str = ""
    source_id: str = ""
    document_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['ReadID'] = self.read_id
        out['ConnectorID'] = self.connector_id
        out['SourceID'] = self.source_id
        out['DocumentID'] = self.document_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeCitedDocMark:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeCitedDocMark")
        obj = cls(
            read_id=_dec_string(_get(data, 'ReadID')),
            connector_id=_dec_string(_get(data, 'ConnectorID')),
            source_id=_dec_string(_get(data, 'SourceID')),
            document_id=_dec_string(_get(data, 'DocumentID')),
        )
        return obj


@dataclass
class KnowledgeConnectorConfig:
    timeout_sec: int = 0
    headers: dict[str, str] = field(default_factory=dict)
    default_sources: list[str] = field(default_factory=list)
    allowed_tools: list[str] = field(default_factory=list)
    extra: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.timeout_sec != 0: out['timeoutSec'] = self.timeout_sec
        if self.headers: out['headers'] = (dict(self.headers) if self.headers is not None else None)
        if self.default_sources: out['defaultSources'] = list(self.default_sources)
        if self.allowed_tools: out['allowedTools'] = list(self.allowed_tools)
        if self.extra: out['extra'] = (dict(self.extra) if self.extra is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeConnectorConfig:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeConnectorConfig")
        obj = cls(
            timeout_sec=_dec_int(_get(data, 'timeoutSec')),
            headers=_dec_str_map(_get(data, 'headers')),
            default_sources=_dec_str_list(_get(data, 'defaultSources')),
            allowed_tools=_dec_str_list(_get(data, 'allowedTools')),
            extra=_dec_str_map(_get(data, 'extra')),
        )
        return obj


@dataclass
class KnowledgeConnector:
    id: str = ""
    owner_user_id: int = 0
    name: str = ""
    type: str = ""
    endpoint: str = ""
    config: KnowledgeConnectorConfig = field(default_factory=KnowledgeConnectorConfig)
    secret_enc: str = ""
    secret_configured: bool = False
    oauth_mode: str = ""
    oauth_status: str = ""
    oauth_expires_at: dt.datetime | None = None
    oauth_client_secret_configured: bool = False
    enabled: bool = False
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['ownerUserId'] = self.owner_user_id
        out['name'] = self.name
        out['type'] = self.type
        out['endpoint'] = self.endpoint
        out['config'] = _wire_struct(self.config)
        out['secretConfigured'] = self.secret_configured
        if self.oauth_mode != "": out['oauthMode'] = self.oauth_mode
        if self.oauth_status != "": out['oauthStatus'] = self.oauth_status
        if self.oauth_expires_at is not None: out['oauthExpiresAt'] = _wire_time_opt(self.oauth_expires_at)
        if self.oauth_client_secret_configured: out['oauthClientSecretConfigured'] = self.oauth_client_secret_configured
        out['enabled'] = self.enabled
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeConnector:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeConnector")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            owner_user_id=_dec_int(_get(data, 'ownerUserId')),
            name=_dec_string(_get(data, 'name')),
            type=_dec_string(_get(data, 'type')),
            endpoint=_dec_string(_get(data, 'endpoint')),
            config=_dec_struct(KnowledgeConnectorConfig, _get(data, 'config')),
            secret_configured=_dec_bool(_get(data, 'secretConfigured')),
            oauth_mode=_dec_string(_get(data, 'oauthMode')),
            oauth_status=_dec_string(_get(data, 'oauthStatus')),
            oauth_expires_at=_parse_time(_get(data, 'oauthExpiresAt')),
            oauth_client_secret_configured=_dec_bool(_get(data, 'oauthClientSecretConfigured')),
            enabled=_dec_bool(_get(data, 'enabled')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class KnowledgeConnectorSecret:
    auth_type: str = ""
    token: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    refresh_token: str = ""
    expires_at: str = ""
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_token_url: str = ""
    oauth_token_auth_method: str = ""
    oauth_resource: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.auth_type != "": out['authType'] = self.auth_type
        if self.token != "": out['token'] = self.token
        if self.headers: out['headers'] = (dict(self.headers) if self.headers is not None else None)
        if self.refresh_token != "": out['refreshToken'] = self.refresh_token
        if self.expires_at != "": out['expiresAt'] = self.expires_at
        if self.oauth_client_id != "": out['oauthClientId'] = self.oauth_client_id
        if self.oauth_client_secret != "": out['oauthClientSecret'] = self.oauth_client_secret
        if self.oauth_token_url != "": out['oauthTokenUrl'] = self.oauth_token_url
        if self.oauth_token_auth_method != "": out['oauthTokenAuthMethod'] = self.oauth_token_auth_method
        if self.oauth_resource != "": out['oauthResource'] = self.oauth_resource
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeConnectorSecret:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeConnectorSecret")
        obj = cls(
            auth_type=_dec_string(_get(data, 'authType')),
            token=_dec_string(_get(data, 'token')),
            headers=_dec_str_map(_get(data, 'headers')),
            refresh_token=_dec_string(_get(data, 'refreshToken')),
            expires_at=_dec_string(_get(data, 'expiresAt')),
            oauth_client_id=_dec_string(_get(data, 'oauthClientId')),
            oauth_client_secret=_dec_string(_get(data, 'oauthClientSecret')),
            oauth_token_url=_dec_string(_get(data, 'oauthTokenUrl')),
            oauth_token_auth_method=_dec_string(_get(data, 'oauthTokenAuthMethod')),
            oauth_resource=_dec_string(_get(data, 'oauthResource')),
        )
        return obj


@dataclass
class KnowledgeConnectorUsage:
    connector_id: str = ""
    connector_name: str = ""
    connector_type: str = ""
    call_count: int = 0
    search_count: int = 0
    read_count: int = 0
    document_hit_count: int = 0
    error_count: int = 0
    last_called_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['connectorId'] = self.connector_id
        if self.connector_name != "": out['connectorName'] = self.connector_name
        if self.connector_type != "": out['connectorType'] = self.connector_type
        out['callCount'] = self.call_count
        out['searchCount'] = self.search_count
        out['readCount'] = self.read_count
        out['documentHitCount'] = self.document_hit_count
        out['errorCount'] = self.error_count
        if self.last_called_at is not None: out['lastCalledAt'] = _wire_time_opt(self.last_called_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeConnectorUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeConnectorUsage")
        obj = cls(
            connector_id=_dec_string(_get(data, 'connectorId')),
            connector_name=_dec_string(_get(data, 'connectorName')),
            connector_type=_dec_string(_get(data, 'connectorType')),
            call_count=_dec_int(_get(data, 'callCount')),
            search_count=_dec_int(_get(data, 'searchCount')),
            read_count=_dec_int(_get(data, 'readCount')),
            document_hit_count=_dec_int(_get(data, 'documentHitCount')),
            error_count=_dec_int(_get(data, 'errorCount')),
            last_called_at=_parse_time(_get(data, 'lastCalledAt')),
        )
        return obj


@dataclass
class KnowledgeDocumentUsage:
    connector_id: str = ""
    connector_name: str = ""
    source_id: str = ""
    source_name: str = ""
    document_id: str = ""
    title: str = ""
    file_name: str = ""
    call_count: int = 0
    search_hit_count: int = 0
    read_count: int = 0
    cited_count: int = 0
    top_callers: list[KnowledgeUsageCallerSummary] = field(default_factory=list)
    last_called_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['connectorId'] = self.connector_id
        if self.connector_name != "": out['connectorName'] = self.connector_name
        if self.source_id != "": out['sourceId'] = self.source_id
        if self.source_name != "": out['sourceName'] = self.source_name
        out['documentId'] = self.document_id
        if self.title != "": out['title'] = self.title
        if self.file_name != "": out['fileName'] = self.file_name
        out['callCount'] = self.call_count
        out['searchHitCount'] = self.search_hit_count
        out['readCount'] = self.read_count
        out['citedCount'] = self.cited_count
        if self.top_callers: out['topCallers'] = _wire_struct_list(self.top_callers)
        if self.last_called_at is not None: out['lastCalledAt'] = _wire_time_opt(self.last_called_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeDocumentUsage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeDocumentUsage")
        obj = cls(
            connector_id=_dec_string(_get(data, 'connectorId')),
            connector_name=_dec_string(_get(data, 'connectorName')),
            source_id=_dec_string(_get(data, 'sourceId')),
            source_name=_dec_string(_get(data, 'sourceName')),
            document_id=_dec_string(_get(data, 'documentId')),
            title=_dec_string(_get(data, 'title')),
            file_name=_dec_string(_get(data, 'fileName')),
            call_count=_dec_int(_get(data, 'callCount')),
            search_hit_count=_dec_int(_get(data, 'searchHitCount')),
            read_count=_dec_int(_get(data, 'readCount')),
            cited_count=_dec_int(_get(data, 'citedCount')),
            top_callers=[_dec_struct(KnowledgeUsageCallerSummary, x) for x in _dec_list(_get(data, 'topCallers'))],
            last_called_at=_parse_time(_get(data, 'lastCalledAt')),
        )
        return obj


@dataclass
class KnowledgeDocumentUsageDelta:
    source_id: str = ""
    source_name: str = ""
    document_id: str = ""
    title: str = ""
    file_name: str = ""
    search_hit: int = 0
    read: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['SourceID'] = self.source_id
        out['SourceName'] = self.source_name
        out['DocumentID'] = self.document_id
        out['Title'] = self.title
        out['FileName'] = self.file_name
        out['SearchHit'] = self.search_hit
        out['Read'] = self.read
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeDocumentUsageDelta:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeDocumentUsageDelta")
        obj = cls(
            source_id=_dec_string(_get(data, 'SourceID')),
            source_name=_dec_string(_get(data, 'SourceName')),
            document_id=_dec_string(_get(data, 'DocumentID')),
            title=_dec_string(_get(data, 'Title')),
            file_name=_dec_string(_get(data, 'FileName')),
            search_hit=_dec_int(_get(data, 'SearchHit')),
            read=_dec_int(_get(data, 'Read')),
        )
        return obj


@dataclass
class KnowledgeEvidence:
    id: str = ""
    connection_id: str = ""
    source_id: str = ""
    source_name: str = ""
    document_id: str = ""
    title: str = ""
    file_name: str = ""
    locator: str = ""
    cited: bool = False
    cited_in: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.connection_id != "": out['connectionId'] = self.connection_id
        if self.source_id != "": out['sourceId'] = self.source_id
        if self.source_name != "": out['sourceName'] = self.source_name
        if self.document_id != "": out['documentId'] = self.document_id
        if self.title != "": out['title'] = self.title
        if self.file_name != "": out['fileName'] = self.file_name
        if self.locator != "": out['locator'] = self.locator
        if self.cited: out['cited'] = self.cited
        if self.cited_in: out['citedIn'] = list(self.cited_in)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeEvidence:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeEvidence")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            connection_id=_dec_string(_get(data, 'connectionId')),
            source_id=_dec_string(_get(data, 'sourceId')),
            source_name=_dec_string(_get(data, 'sourceName')),
            document_id=_dec_string(_get(data, 'documentId')),
            title=_dec_string(_get(data, 'title')),
            file_name=_dec_string(_get(data, 'fileName')),
            locator=_dec_string(_get(data, 'locator')),
            cited=_dec_bool(_get(data, 'cited')),
            cited_in=_dec_str_list(_get(data, 'citedIn')),
        )
        return obj


@dataclass
class KnowledgeRead:
    id: str = ""
    origin: str = ""
    server_id: str = ""
    tool: str = ""
    status: str = ""
    read_full: bool = False
    warning: str = ""
    attempt: int = 0
    cited: bool = False
    cited_in: list[str] = field(default_factory=list)
    query: str = ""
    targets: list[str] = field(default_factory=list)
    evidences: list[KnowledgeEvidence] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.origin != "": out['origin'] = self.origin
        out['serverId'] = self.server_id
        out['tool'] = self.tool
        out['status'] = self.status
        if self.read_full: out['readFull'] = self.read_full
        if self.warning != "": out['warning'] = self.warning
        if self.attempt != 0: out['attempt'] = self.attempt
        if self.cited: out['cited'] = self.cited
        if self.cited_in: out['citedIn'] = list(self.cited_in)
        if self.query != "": out['query'] = self.query
        if self.targets: out['targets'] = list(self.targets)
        if self.evidences: out['evidences'] = _wire_struct_list(self.evidences)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeRead:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeRead")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            origin=_dec_string(_get(data, 'origin')),
            server_id=_dec_string(_get(data, 'serverId')),
            tool=_dec_string(_get(data, 'tool')),
            status=_dec_string(_get(data, 'status')),
            read_full=_dec_bool(_get(data, 'readFull')),
            warning=_dec_string(_get(data, 'warning')),
            attempt=_dec_int(_get(data, 'attempt')),
            cited=_dec_bool(_get(data, 'cited')),
            cited_in=_dec_str_list(_get(data, 'citedIn')),
            query=_dec_string(_get(data, 'query')),
            targets=_dec_str_list(_get(data, 'targets')),
            evidences=[_dec_struct(KnowledgeEvidence, x) for x in _dec_list(_get(data, 'evidences'))],
        )
        return obj


@dataclass
class KnowledgeRef:
    connector_id: str = ""
    mode: str = ""
    sources: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['connectorId'] = self.connector_id
        out['mode'] = self.mode
        if self.sources: out['sources'] = list(self.sources)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeRef")
        obj = cls(
            connector_id=_dec_string(_get(data, 'connectorId')),
            mode=_dec_string(_get(data, 'mode')),
            sources=_dec_str_list(_get(data, 'sources')),
        )
        if not obj.connector_id.strip():
            obj.connector_id = _dec_string(_get(data, "mcpServerId"))
        return obj


@dataclass
class KnowledgeSettings:
    enabled: bool = False
    url: str = ""
    token: str = ""
    token_configured: bool = False
    write_enabled: bool = False
    default_sources: list[str] = field(default_factory=list)
    project_sources: dict[str, list[str]] = field(default_factory=dict)
    updated_by: str = ""
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['enabled'] = self.enabled
        out['url'] = self.url
        if self.token != "": out['token'] = self.token
        out['tokenConfigured'] = self.token_configured
        out['writeEnabled'] = self.write_enabled
        if self.default_sources: out['defaultSources'] = list(self.default_sources)
        if self.project_sources: out['projectSources'] = ({k: list(vs) for k, vs in self.project_sources.items()} if self.project_sources is not None else None)
        if self.updated_by != "": out['updatedBy'] = self.updated_by
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeSettings:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeSettings")
        obj = cls(
            enabled=_dec_bool(_get(data, 'enabled')),
            url=_dec_string(_get(data, 'url')),
            token=_dec_string(_get(data, 'token')),
            token_configured=_dec_bool(_get(data, 'tokenConfigured')),
            write_enabled=_dec_bool(_get(data, 'writeEnabled')),
            default_sources=_dec_str_list(_get(data, 'defaultSources')),
            project_sources=_dec_str_list_map(_get(data, 'projectSources')),
            updated_by=_dec_string(_get(data, 'updatedBy')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class KnowledgeSubmission:
    id: str = ""
    project_id: str = ""
    run_id: str = ""
    node_id: str = ""
    artifact_id: str = ""
    issue_id: str = ""
    workflow_id: str = ""
    title: str = ""
    source: str = ""
    path: str = ""
    content: str = ""
    status: str = ""
    commit: str = ""
    error: str = ""
    review_note: str = ""
    created_by: str = ""
    reviewed_by: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    published_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.project_id != "": out['projectId'] = self.project_id
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.artifact_id != "": out['artifactId'] = self.artifact_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        out['title'] = self.title
        out['source'] = self.source
        out['path'] = self.path
        if self.content != "": out['content'] = self.content
        out['status'] = self.status
        if self.commit != "": out['commit'] = self.commit
        if self.error != "": out['error'] = self.error
        if self.review_note != "": out['reviewNote'] = self.review_note
        if self.created_by != "": out['createdBy'] = self.created_by
        if self.reviewed_by != "": out['reviewedBy'] = self.reviewed_by
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        out['publishedAt'] = _wire_time(self.published_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeSubmission:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeSubmission")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            artifact_id=_dec_string(_get(data, 'artifactId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            title=_dec_string(_get(data, 'title')),
            source=_dec_string(_get(data, 'source')),
            path=_dec_string(_get(data, 'path')),
            content=_dec_string(_get(data, 'content')),
            status=_dec_string(_get(data, 'status')),
            commit=_dec_string(_get(data, 'commit')),
            error=_dec_string(_get(data, 'error')),
            review_note=_dec_string(_get(data, 'reviewNote')),
            created_by=_dec_string(_get(data, 'createdBy')),
            reviewed_by=_dec_string(_get(data, 'reviewedBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            published_at=_parse_time(_get(data, 'publishedAt')),
        )
        return obj


@dataclass
class KnowledgeUsageCaller:
    kind: str = ""
    workflow_id: str = ""
    workflow_name: str = ""
    run_id: str = ""
    node_id: str = ""
    node_name: str = ""
    agent_id: str = ""
    agent_name: str = ""
    session_id: str = ""
    session_title: str = ""
    space_id: str = ""
    space_title: str = ""
    issue_id: str = ""
    issue_title: str = ""
    project_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.kind != "": out['kind'] = self.kind
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.workflow_name != "": out['workflowName'] = self.workflow_name
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.node_name != "": out['nodeName'] = self.node_name
        if self.agent_id != "": out['agentId'] = self.agent_id
        if self.agent_name != "": out['agentName'] = self.agent_name
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.session_title != "": out['sessionTitle'] = self.session_title
        if self.space_id != "": out['spaceId'] = self.space_id
        if self.space_title != "": out['spaceTitle'] = self.space_title
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.issue_title != "": out['issueTitle'] = self.issue_title
        if self.project_id != "": out['projectId'] = self.project_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageCaller:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageCaller")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            node_name=_dec_string(_get(data, 'nodeName')),
            agent_id=_dec_string(_get(data, 'agentId')),
            agent_name=_dec_string(_get(data, 'agentName')),
            session_id=_dec_string(_get(data, 'sessionId')),
            session_title=_dec_string(_get(data, 'sessionTitle')),
            space_id=_dec_string(_get(data, 'spaceId')),
            space_title=_dec_string(_get(data, 'spaceTitle')),
            issue_id=_dec_string(_get(data, 'issueId')),
            issue_title=_dec_string(_get(data, 'issueTitle')),
            project_id=_dec_string(_get(data, 'projectId')),
        )
        return obj


@dataclass
class KnowledgeUsageCallerSummary:
    kind: str = ""
    label: str = ""
    sub_label: str = ""
    call_count: int = 0
    cited_count: int = 0
    workflow_id: str = ""
    run_id: str = ""
    node_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    space_id: str = ""
    issue_id: str = ""
    project_id: str = ""
    last_called_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['kind'] = self.kind
        out['label'] = self.label
        if self.sub_label != "": out['subLabel'] = self.sub_label
        out['callCount'] = self.call_count
        out['citedCount'] = self.cited_count
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.agent_id != "": out['agentId'] = self.agent_id
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.space_id != "": out['spaceId'] = self.space_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.project_id != "": out['projectId'] = self.project_id
        if self.last_called_at is not None: out['lastCalledAt'] = _wire_time_opt(self.last_called_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageCallerSummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageCallerSummary")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            label=_dec_string(_get(data, 'label')),
            sub_label=_dec_string(_get(data, 'subLabel')),
            call_count=_dec_int(_get(data, 'callCount')),
            cited_count=_dec_int(_get(data, 'citedCount')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            agent_id=_dec_string(_get(data, 'agentId')),
            session_id=_dec_string(_get(data, 'sessionId')),
            space_id=_dec_string(_get(data, 'spaceId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            project_id=_dec_string(_get(data, 'projectId')),
            last_called_at=_parse_time(_get(data, 'lastCalledAt')),
        )
        return obj


@dataclass
class KnowledgeUsageDelta:
    read_id: str = ""
    connector_id: str = ""
    tool: str = ""
    query: str = ""
    caller: KnowledgeUsageCaller = field(default_factory=KnowledgeUsageCaller)
    search: int = 0
    read: int = 0
    error: int = 0
    called_at: dt.datetime | None = None
    documents: list[KnowledgeDocumentUsageDelta] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['ReadID'] = self.read_id
        out['ConnectorID'] = self.connector_id
        out['Tool'] = self.tool
        out['Query'] = self.query
        out['Caller'] = _wire_struct(self.caller)
        out['Search'] = self.search
        out['Read'] = self.read
        out['Error'] = self.error
        out['CalledAt'] = _wire_time(self.called_at)
        out['Documents'] = _wire_struct_list(self.documents)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageDelta:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageDelta")
        obj = cls(
            read_id=_dec_string(_get(data, 'ReadID')),
            connector_id=_dec_string(_get(data, 'ConnectorID')),
            tool=_dec_string(_get(data, 'Tool')),
            query=_dec_string(_get(data, 'Query')),
            caller=_dec_struct(KnowledgeUsageCaller, _get(data, 'Caller')),
            search=_dec_int(_get(data, 'Search')),
            read=_dec_int(_get(data, 'Read')),
            error=_dec_int(_get(data, 'Error')),
            called_at=_parse_time(_get(data, 'CalledAt')),
            documents=[_dec_struct(KnowledgeDocumentUsageDelta, x) for x in _dec_list(_get(data, 'Documents'))],
        )
        return obj


@dataclass
class KnowledgeUsageEvent:
    id: int = 0
    read_id: str = ""
    connector_id: str = ""
    connector_name: str = ""
    connector_type: str = ""
    source_id: str = ""
    source_name: str = ""
    document_id: str = ""
    title: str = ""
    file_name: str = ""
    action: str = ""
    tool: str = ""
    query: str = ""
    cited: bool = False
    called_at: dt.datetime | None = None
    caller: KnowledgeUsageCaller = field(default_factory=KnowledgeUsageCaller)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.read_id != "": out['readId'] = self.read_id
        out['connectorId'] = self.connector_id
        if self.connector_name != "": out['connectorName'] = self.connector_name
        if self.connector_type != "": out['connectorType'] = self.connector_type
        if self.source_id != "": out['sourceId'] = self.source_id
        if self.source_name != "": out['sourceName'] = self.source_name
        out['documentId'] = self.document_id
        if self.title != "": out['title'] = self.title
        if self.file_name != "": out['fileName'] = self.file_name
        out['action'] = self.action
        if self.tool != "": out['tool'] = self.tool
        if self.query != "": out['query'] = self.query
        out['cited'] = self.cited
        out['calledAt'] = _wire_time(self.called_at)
        out['caller'] = _wire_struct(self.caller)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageEvent")
        obj = cls(
            id=_dec_int(_get(data, 'id')),
            read_id=_dec_string(_get(data, 'readId')),
            connector_id=_dec_string(_get(data, 'connectorId')),
            connector_name=_dec_string(_get(data, 'connectorName')),
            connector_type=_dec_string(_get(data, 'connectorType')),
            source_id=_dec_string(_get(data, 'sourceId')),
            source_name=_dec_string(_get(data, 'sourceName')),
            document_id=_dec_string(_get(data, 'documentId')),
            title=_dec_string(_get(data, 'title')),
            file_name=_dec_string(_get(data, 'fileName')),
            action=_dec_string(_get(data, 'action')),
            tool=_dec_string(_get(data, 'tool')),
            query=_dec_string(_get(data, 'query')),
            cited=_dec_bool(_get(data, 'cited')),
            called_at=_parse_time(_get(data, 'calledAt')),
            caller=_dec_struct(KnowledgeUsageCaller, _get(data, 'caller')),
        )
        return obj


@dataclass
class KnowledgeUsageEventFilter:
    connector_id: str = ""
    document_id: str = ""
    caller_kind: str = ""
    query: str = ""
    limit: int = 0
    offset: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['ConnectorID'] = self.connector_id
        out['DocumentID'] = self.document_id
        out['CallerKind'] = self.caller_kind
        out['Query'] = self.query
        out['Limit'] = self.limit
        out['Offset'] = self.offset
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageEventFilter:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageEventFilter")
        obj = cls(
            connector_id=_dec_string(_get(data, 'ConnectorID')),
            document_id=_dec_string(_get(data, 'DocumentID')),
            caller_kind=_dec_string(_get(data, 'CallerKind')),
            query=_dec_string(_get(data, 'Query')),
            limit=_dec_int(_get(data, 'Limit')),
            offset=_dec_int(_get(data, 'Offset')),
        )
        return obj


@dataclass
class KnowledgeUsageEventPage:
    items: list[KnowledgeUsageEvent] = field(default_factory=list)
    total: int = 0
    has_more: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['items'] = _wire_struct_list(self.items)
        out['total'] = self.total
        out['hasMore'] = self.has_more
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageEventPage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageEventPage")
        obj = cls(
            items=[_dec_struct(KnowledgeUsageEvent, x) for x in _dec_list(_get(data, 'items'))],
            total=_dec_int(_get(data, 'total')),
            has_more=_dec_bool(_get(data, 'hasMore')),
        )
        return obj


@dataclass
class KnowledgeUsageSummary:
    total_calls: int = 0
    total_document_calls: int = 0
    total_cited_count: int = 0
    connectors: list[KnowledgeConnectorUsage] = field(default_factory=list)
    documents: list[KnowledgeDocumentUsage] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['totalCalls'] = self.total_calls
        out['totalDocumentCalls'] = self.total_document_calls
        out['totalCitedCount'] = self.total_cited_count
        out['connectors'] = _wire_struct_list(self.connectors)
        out['documents'] = _wire_struct_list(self.documents)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> KnowledgeUsageSummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type KnowledgeUsageSummary")
        obj = cls(
            total_calls=_dec_int(_get(data, 'totalCalls')),
            total_document_calls=_dec_int(_get(data, 'totalDocumentCalls')),
            total_cited_count=_dec_int(_get(data, 'totalCitedCount')),
            connectors=[_dec_struct(KnowledgeConnectorUsage, x) for x in _dec_list(_get(data, 'connectors'))],
            documents=[_dec_struct(KnowledgeDocumentUsage, x) for x in _dec_list(_get(data, 'documents'))],
        )
        return obj


@dataclass
class TelemetryContext:
    language: str = ""
    execution_pinned: bool = False
    project_id: str = ""
    issue_id: str = ""
    tapdid: str = ""
    responsible_user_id: int = 0
    clarification_input: ClarificationInput | None = None
    knowledge_refs: list[KnowledgeRef] | None = None
    execution_mode: str = ""
    execution_runner_id: str = ""
    workflow_runner_pinned: bool = False
    issue_runner_id: str = ""
    execution_pool: str = ""
    runner_workspace_layout: str = ""
    issue_number: int = 0
    task_id: str = ""
    schedule_job_id: str = ""
    shared_schedule_id: str = ""
    shared_schedule_version: int = 0
    bot_origin_id: str = ""
    run_id: str = ""
    parent_run_id: str = ""
    parent_node_id: str = ""
    workspace_run_id: str = ""
    workflow_id: str = ""
    workflow_version: int = 0
    node_id: str = ""
    metric_stage: str = ""
    attempt: int = 0
    agent_id: str = ""
    agent_version: int = 0
    executor_id: str = ""
    sandbox_id: str = ""
    session_id: str = ""
    trace_id: str = ""
    span_id: str = ""
    parent_span_id: str = ""
    purpose: str = ""
    evolution_replay_id: str = ""
    evolution_canary_ids: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.language != "": out['language'] = self.language
        if self.execution_pinned: out['executionPinned'] = self.execution_pinned
        if self.project_id != "": out['projectId'] = self.project_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.tapdid != "": out['tapdId'] = self.tapdid
        if self.responsible_user_id != 0: out['responsibleUserId'] = self.responsible_user_id
        if self.clarification_input is not None: out['clarificationInput'] = (self.clarification_input.to_wire() if self.clarification_input is not None else None)
        if self.knowledge_refs is not None: out['knowledgeRefs'] = (_wire_struct_list(self.knowledge_refs) if self.knowledge_refs is not None else None)
        if self.execution_mode != "": out['executionMode'] = self.execution_mode
        if self.execution_runner_id != "": out['executionRunnerId'] = self.execution_runner_id
        if self.workflow_runner_pinned: out['workflowRunnerPinned'] = self.workflow_runner_pinned
        if self.issue_runner_id != "": out['issueRunnerId'] = self.issue_runner_id
        if self.execution_pool != "": out['executionPool'] = self.execution_pool
        if self.runner_workspace_layout != "": out['runnerWorkspaceLayout'] = self.runner_workspace_layout
        if self.issue_number != 0: out['issueNumber'] = self.issue_number
        if self.task_id != "": out['taskId'] = self.task_id
        if self.schedule_job_id != "": out['scheduleJobId'] = self.schedule_job_id
        if self.shared_schedule_id != "": out['sharedScheduleId'] = self.shared_schedule_id
        if self.shared_schedule_version != 0: out['sharedScheduleVersion'] = self.shared_schedule_version
        if self.bot_origin_id != "": out['botOriginId'] = self.bot_origin_id
        out['runId'] = self.run_id
        if self.parent_run_id != "": out['parentRunId'] = self.parent_run_id
        if self.parent_node_id != "": out['parentNodeId'] = self.parent_node_id
        if self.workspace_run_id != "": out['workspaceRunId'] = self.workspace_run_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.workflow_version != 0: out['workflowVersion'] = self.workflow_version
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.metric_stage != "": out['metricStage'] = self.metric_stage
        if self.attempt != 0: out['attempt'] = self.attempt
        if self.agent_id != "": out['agentId'] = self.agent_id
        if self.agent_version != 0: out['agentVersion'] = self.agent_version
        if self.executor_id != "": out['executorId'] = self.executor_id
        if self.sandbox_id != "": out['sandboxId'] = self.sandbox_id
        if self.session_id != "": out['sessionId'] = self.session_id
        out['traceId'] = self.trace_id
        if self.span_id != "": out['spanId'] = self.span_id
        if self.parent_span_id != "": out['parentSpanId'] = self.parent_span_id
        if self.purpose != "": out['purpose'] = self.purpose
        if self.evolution_replay_id != "": out['evolutionReplayId'] = self.evolution_replay_id
        if self.evolution_canary_ids: out['evolutionCanaryIds'] = list(self.evolution_canary_ids)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> TelemetryContext:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type TelemetryContext")
        obj = cls(
            language=_dec_string(_get(data, 'language')),
            execution_pinned=_dec_bool(_get(data, 'executionPinned')),
            project_id=_dec_string(_get(data, 'projectId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            tapdid=_dec_string(_get(data, 'tapdId')),
            responsible_user_id=_dec_int(_get(data, 'responsibleUserId')),
            clarification_input=_dec_opt_struct(ClarificationInput, _get(data, 'clarificationInput')),
            knowledge_refs=_dec_opt_struct_list(KnowledgeRef, _get(data, 'knowledgeRefs')),
            execution_mode=_dec_string(_get(data, 'executionMode')),
            execution_runner_id=_dec_string(_get(data, 'executionRunnerId')),
            workflow_runner_pinned=_dec_bool(_get(data, 'workflowRunnerPinned')),
            issue_runner_id=_dec_string(_get(data, 'issueRunnerId')),
            execution_pool=_dec_string(_get(data, 'executionPool')),
            runner_workspace_layout=_dec_string(_get(data, 'runnerWorkspaceLayout')),
            issue_number=_dec_int(_get(data, 'issueNumber')),
            task_id=_dec_string(_get(data, 'taskId')),
            schedule_job_id=_dec_string(_get(data, 'scheduleJobId')),
            shared_schedule_id=_dec_string(_get(data, 'sharedScheduleId')),
            shared_schedule_version=_dec_int(_get(data, 'sharedScheduleVersion')),
            bot_origin_id=_dec_string(_get(data, 'botOriginId')),
            run_id=_dec_string(_get(data, 'runId')),
            parent_run_id=_dec_string(_get(data, 'parentRunId')),
            parent_node_id=_dec_string(_get(data, 'parentNodeId')),
            workspace_run_id=_dec_string(_get(data, 'workspaceRunId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_version=_dec_int(_get(data, 'workflowVersion')),
            node_id=_dec_string(_get(data, 'nodeId')),
            metric_stage=_dec_string(_get(data, 'metricStage')),
            attempt=_dec_int(_get(data, 'attempt')),
            agent_id=_dec_string(_get(data, 'agentId')),
            agent_version=_dec_int(_get(data, 'agentVersion')),
            executor_id=_dec_string(_get(data, 'executorId')),
            sandbox_id=_dec_string(_get(data, 'sandboxId')),
            session_id=_dec_string(_get(data, 'sessionId')),
            trace_id=_dec_string(_get(data, 'traceId')),
            span_id=_dec_string(_get(data, 'spanId')),
            parent_span_id=_dec_string(_get(data, 'parentSpanId')),
            purpose=_dec_string(_get(data, 'purpose')),
            evolution_replay_id=_dec_string(_get(data, 'evolutionReplayId')),
            evolution_canary_ids=_dec_str_list(_get(data, 'evolutionCanaryIds')),
        )
        return obj


@dataclass
class TelemetrySource:
    layer: str = ""
    adapter: str = ""
    provider: str = ""
    protocol: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['layer'] = self.layer
        out['adapter'] = self.adapter
        if self.provider != "": out['provider'] = self.provider
        if self.protocol != "": out['protocol'] = self.protocol
        return out

    @classmethod
    def from_wire(cls, data: Any) -> TelemetrySource:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type TelemetrySource")
        obj = cls(
            layer=_dec_string(_get(data, 'layer')),
            adapter=_dec_string(_get(data, 'adapter')),
            provider=_dec_string(_get(data, 'provider')),
            protocol=_dec_string(_get(data, 'protocol')),
        )
        return obj


@dataclass
class LogRecord:
    spec_version: str = ""
    id: str = ""
    sequence: int = 0
    timestamp: dt.datetime | None = None
    level: str = ""
    stream: str = ""
    body: str = ""
    source: TelemetrySource = field(default_factory=TelemetrySource)
    context: TelemetryContext = field(default_factory=TelemetryContext)
    attributes: dict[str, Any] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['specVersion'] = self.spec_version
        out['id'] = self.id
        out['sequence'] = self.sequence
        out['timestamp'] = _wire_time(self.timestamp)
        out['level'] = self.level
        out['stream'] = self.stream
        out['body'] = self.body
        out['source'] = _wire_struct(self.source)
        out['context'] = _wire_struct(self.context)
        if self.attributes: out['attributes'] = (dict(self.attributes) if self.attributes is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> LogRecord:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type LogRecord")
        obj = cls(
            spec_version=_dec_string(_get(data, 'specVersion')),
            id=_dec_string(_get(data, 'id')),
            sequence=_dec_int(_get(data, 'sequence')),
            timestamp=_parse_time(_get(data, 'timestamp')),
            level=_dec_string(_get(data, 'level')),
            stream=_dec_string(_get(data, 'stream')),
            body=_dec_string(_get(data, 'body')),
            source=_dec_struct(TelemetrySource, _get(data, 'source')),
            context=_dec_struct(TelemetryContext, _get(data, 'context')),
            attributes=_dec_any_map(_get(data, 'attributes')),
        )
        return obj


@dataclass
class MCPFileRef:
    path: str = ""
    size: int = 0
    sha256: str = ""
    mode: int = 0
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['path'] = self.path
        out['size'] = self.size
        if self.sha256 != "": out['sha256'] = self.sha256
        if self.mode != 0: out['mode'] = self.mode
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> MCPFileRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type MCPFileRef")
        obj = cls(
            path=_dec_string(_get(data, 'path')),
            size=_dec_int(_get(data, 'size')),
            sha256=_dec_string(_get(data, 'sha256')),
            mode=_dec_int(_get(data, 'mode')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class MCPServerDefinition:
    id: str = ""
    name: str = ""
    project_id: str = ""
    market_id: str = ""
    scope: str = ""
    owner_user_id: int = 0
    icon_url: str = ""
    description: str = ""
    transport: str = ""
    command: str = ""
    args: list[str] = field(default_factory=list)
    url: str = ""
    environment: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    install_script: str = ""
    working_directory: str = ""
    path_entries: list[str] = field(default_factory=list)
    file_refs: list[MCPFileRef] = field(default_factory=list)
    auth_type: str = ""
    credential_kind: str = ""
    timeout_sec: int = 0
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.market_id != "": out['marketId'] = self.market_id
        if self.scope != "": out['scope'] = self.scope
        if self.owner_user_id != 0: out['ownerUserId'] = self.owner_user_id
        if self.icon_url != "": out['iconUrl'] = self.icon_url
        out['description'] = self.description
        out['transport'] = self.transport
        if self.command != "": out['command'] = self.command
        if self.args: out['args'] = list(self.args)
        if self.url != "": out['url'] = self.url
        if self.environment: out['environment'] = (dict(self.environment) if self.environment is not None else None)
        if self.headers: out['headers'] = (dict(self.headers) if self.headers is not None else None)
        if self.install_script != "": out['installScript'] = self.install_script
        if self.working_directory != "": out['workingDirectory'] = self.working_directory
        if self.path_entries: out['pathEntries'] = list(self.path_entries)
        if self.file_refs: out['fileRefs'] = _wire_struct_list(self.file_refs)
        if self.auth_type != "": out['authType'] = self.auth_type
        if self.credential_kind != "": out['credentialKind'] = self.credential_kind
        out['timeoutSec'] = self.timeout_sec
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> MCPServerDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type MCPServerDefinition")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            market_id=_dec_string(_get(data, 'marketId')),
            scope=_dec_string(_get(data, 'scope')),
            owner_user_id=_dec_int(_get(data, 'ownerUserId')),
            icon_url=_dec_string(_get(data, 'iconUrl')),
            description=_dec_string(_get(data, 'description')),
            transport=_dec_string(_get(data, 'transport')),
            command=_dec_string(_get(data, 'command')),
            args=_dec_str_list(_get(data, 'args')),
            url=_dec_string(_get(data, 'url')),
            environment=_dec_str_map(_get(data, 'environment')),
            headers=_dec_str_map(_get(data, 'headers')),
            install_script=_dec_string(_get(data, 'installScript')),
            working_directory=_dec_string(_get(data, 'workingDirectory')),
            path_entries=_dec_str_list(_get(data, 'pathEntries')),
            file_refs=[_dec_struct(MCPFileRef, x) for x in _dec_list(_get(data, 'fileRefs'))],
            auth_type=_dec_string(_get(data, 'authType')),
            credential_kind=_dec_string(_get(data, 'credentialKind')),
            timeout_sec=_dec_int(_get(data, 'timeoutSec')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class MRDeliveryKey:
    project: str = ""
    iid: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Project'] = self.project
        out['IID'] = self.iid
        return out

    @classmethod
    def from_wire(cls, data: Any) -> MRDeliveryKey:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type MRDeliveryKey")
        obj = cls(
            project=_dec_string(_get(data, 'Project')),
            iid=_dec_int(_get(data, 'IID')),
        )
        return obj


@dataclass
class MRDeliveryState:
    mr_project: str = ""
    mriid: int = 0
    mrurl: str = ""
    state: str = ""
    target_branch: str = ""
    issue_id: str = ""
    registered_by: int = 0
    merged_at: dt.datetime | None = None
    checked_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['mrProject'] = self.mr_project
        out['mrIid'] = self.mriid
        if self.mrurl != "": out['mrUrl'] = self.mrurl
        out['state'] = self.state
        if self.target_branch != "": out['targetBranch'] = self.target_branch
        if self.issue_id != "": out['issueId'] = self.issue_id
        out['mergedAt'] = _wire_time(self.merged_at)
        out['checkedAt'] = _wire_time(self.checked_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> MRDeliveryState:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type MRDeliveryState")
        obj = cls(
            mr_project=_dec_string(_get(data, 'mrProject')),
            mriid=_dec_int(_get(data, 'mrIid')),
            mrurl=_dec_string(_get(data, 'mrUrl')),
            state=_dec_string(_get(data, 'state')),
            target_branch=_dec_string(_get(data, 'targetBranch')),
            issue_id=_dec_string(_get(data, 'issueId')),
            merged_at=_parse_time(_get(data, 'mergedAt')),
            checked_at=_parse_time(_get(data, 'checkedAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class MetricPoint:
    name: str = ""
    value: float = 0
    unit: str = ""
    kind: str = ""
    dimensions: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['value'] = self.value
        out['unit'] = self.unit
        out['kind'] = self.kind
        if self.dimensions: out['dimensions'] = (dict(self.dimensions) if self.dimensions is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> MetricPoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type MetricPoint")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            value=_dec_float(_get(data, 'value')),
            unit=_dec_string(_get(data, 'unit')),
            kind=_dec_string(_get(data, 'kind')),
            dimensions=_dec_str_map(_get(data, 'dimensions')),
        )
        return obj


@dataclass
class ModelObservation:
    provider: str = ""
    model: str = ""
    operation: str = ""
    finish_reason: str = ""
    context_window: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.provider != "": out['provider'] = self.provider
        if self.model != "": out['model'] = self.model
        if self.operation != "": out['operation'] = self.operation
        if self.finish_reason != "": out['finishReason'] = self.finish_reason
        if self.context_window != 0: out['contextWindow'] = self.context_window
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ModelObservation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ModelObservation")
        obj = cls(
            provider=_dec_string(_get(data, 'provider')),
            model=_dec_string(_get(data, 'model')),
            operation=_dec_string(_get(data, 'operation')),
            finish_reason=_dec_string(_get(data, 'finishReason')),
            context_window=_dec_int(_get(data, 'contextWindow')),
        )
        return obj


@dataclass
class NodeApprovers:
    user_ids: list[int] = field(default_factory=list)
    roles: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.user_ids: out['userIds'] = list(self.user_ids)
        if self.roles: out['roles'] = list(self.roles)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NodeApprovers:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NodeApprovers")
        obj = cls(
            user_ids=_dec_int_list(_get(data, 'userIds')),
            roles=_dec_str_list(_get(data, 'roles')),
        )
        return obj


@dataclass
class NodeDecisionExpectation:
    status: str = ""
    attempt: int = 0
    rework_count: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['status'] = self.status
        out['attempt'] = self.attempt
        out['reworkCount'] = self.rework_count
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NodeDecisionExpectation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NodeDecisionExpectation")
        obj = cls(
            status=_dec_string(_get(data, 'status')),
            attempt=_dec_int(_get(data, 'attempt')),
            rework_count=_dec_int(_get(data, 'reworkCount')),
        )
        return obj


@dataclass
class NotificationBinding:
    bot_id: str = ""
    events: list[str] = field(default_factory=list)
    template: str = ""
    scope: str = ""
    content_mode: str = ""
    ai_instruction: str = ""
    waiting_policy: str = ""
    mentions: BotMentions | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['botId'] = self.bot_id
        out['events'] = list(self.events)
        if self.template != "": out['template'] = self.template
        if self.scope != "": out['scope'] = self.scope
        if self.content_mode != "": out['contentMode'] = self.content_mode
        if self.ai_instruction != "": out['aiInstruction'] = self.ai_instruction
        if self.waiting_policy != "": out['waitingPolicy'] = self.waiting_policy
        if self.mentions is not None: out['mentions'] = (self.mentions.to_wire() if self.mentions is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NotificationBinding:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NotificationBinding")
        obj = cls(
            bot_id=_dec_string(_get(data, 'botId')),
            events=_dec_str_list(_get(data, 'events')),
            template=_dec_string(_get(data, 'template')),
            scope=_dec_string(_get(data, 'scope')),
            content_mode=_dec_string(_get(data, 'contentMode')),
            ai_instruction=_dec_string(_get(data, 'aiInstruction')),
            waiting_policy=_dec_string(_get(data, 'waitingPolicy')),
            mentions=_dec_opt_struct(BotMentions, _get(data, 'mentions')),
        )
        return obj


@dataclass
class NotificationBot:
    id: str = ""
    project_id: str = ""
    owner_id: int = 0
    model: str = ""
    name: str = ""
    channel: str = ""
    bot_id: str = ""
    interaction_enabled: bool = False
    enabled: bool = False
    secret_configured: bool = False
    target: BotChat | None = None
    health: str = ""
    last_checked_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    write_approval: str = ""
    card_template_id: str = ""
    config_version: int = 0
    credential_version: int = 0
    credential_format: str = ""
    tenant_key: str = ""
    tenant_name: str = ""
    tenant_state: str = ""
    tenant_candidate: TenantCandidate | None = None
    tenant_confirmed_by: int = 0
    tenant_confirmed_at: dt.datetime | None = None
    tenant_expected: str = ""
    tenant_expected_by: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['ownerId'] = self.owner_id
        if self.model != "": out['model'] = self.model
        out['name'] = self.name
        if self.channel != "": out['channel'] = self.channel
        out['botId'] = self.bot_id
        out['interactionEnabled'] = self.interaction_enabled
        out['enabled'] = self.enabled
        out['secretConfigured'] = self.secret_configured
        if self.target is not None: out['target'] = (self.target.to_wire() if self.target is not None else None)
        out['health'] = self.health
        if self.last_checked_at is not None: out['lastCheckedAt'] = _wire_time_opt(self.last_checked_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.write_approval != "": out['writeApproval'] = self.write_approval
        if self.card_template_id != "": out['cardTemplateId'] = self.card_template_id
        out['configVersion'] = self.config_version
        out['credentialVersion'] = self.credential_version
        if self.credential_format != "": out['credentialFormat'] = self.credential_format
        if self.tenant_key != "": out['tenantKey'] = self.tenant_key
        if self.tenant_name != "": out['tenantName'] = self.tenant_name
        if self.tenant_state != "": out['tenantState'] = self.tenant_state
        if self.tenant_candidate is not None: out['tenantCandidate'] = (self.tenant_candidate.to_wire() if self.tenant_candidate is not None else None)
        if self.tenant_confirmed_by != 0: out['tenantConfirmedBy'] = self.tenant_confirmed_by
        if self.tenant_confirmed_at is not None: out['tenantConfirmedAt'] = _wire_time_opt(self.tenant_confirmed_at)
        if self.tenant_expected != "": out['tenantExpected'] = self.tenant_expected
        if self.tenant_expected_by != 0: out['tenantExpectedBy'] = self.tenant_expected_by
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NotificationBot:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NotificationBot")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            owner_id=_dec_int(_get(data, 'ownerId')),
            model=_dec_string(_get(data, 'model')),
            name=_dec_string(_get(data, 'name')),
            channel=_dec_string(_get(data, 'channel')),
            bot_id=_dec_string(_get(data, 'botId')),
            interaction_enabled=_dec_bool(_get(data, 'interactionEnabled')),
            enabled=_dec_bool(_get(data, 'enabled')),
            secret_configured=_dec_bool(_get(data, 'secretConfigured')),
            target=_dec_opt_struct(BotChat, _get(data, 'target')),
            health=_dec_string(_get(data, 'health')),
            last_checked_at=_parse_time(_get(data, 'lastCheckedAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            write_approval=_dec_string(_get(data, 'writeApproval')),
            card_template_id=_dec_string(_get(data, 'cardTemplateId')),
            config_version=_dec_int(_get(data, 'configVersion')),
            credential_version=_dec_int(_get(data, 'credentialVersion')),
            credential_format=_dec_string(_get(data, 'credentialFormat')),
            tenant_key=_dec_string(_get(data, 'tenantKey')),
            tenant_name=_dec_string(_get(data, 'tenantName')),
            tenant_state=_dec_string(_get(data, 'tenantState')),
            tenant_candidate=_dec_opt_struct(TenantCandidate, _get(data, 'tenantCandidate')),
            tenant_confirmed_by=_dec_int(_get(data, 'tenantConfirmedBy')),
            tenant_confirmed_at=_parse_time(_get(data, 'tenantConfirmedAt')),
            tenant_expected=_dec_string(_get(data, 'tenantExpected')),
            tenant_expected_by=_dec_int(_get(data, 'tenantExpectedBy')),
        )
        return obj


@dataclass
class NotificationContext:
    language: str = ""
    values: dict[str, str] = field(default_factory=dict)
    result: str = ""
    fallback: str = ""
    source_type: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.language != "": out['Language'] = self.language
        out['Values'] = (dict(self.values) if self.values is not None else None)
        out['Result'] = self.result
        out['Fallback'] = self.fallback
        out['SourceType'] = self.source_type
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NotificationContext:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NotificationContext")
        obj = cls(
            language=_dec_string(_get(data, 'Language')),
            values=_dec_str_map(_get(data, 'Values')),
            result=_dec_string(_get(data, 'Result')),
            fallback=_dec_string(_get(data, 'Fallback')),
            source_type=_dec_string(_get(data, 'SourceType')),
        )
        return obj


@dataclass
class NotificationDelivery:
    report_request: str = ""
    report_state: str = ""
    report_model: str = ""
    report_error: str = ""
    waiting_policy: str = ""
    source_type: str = ""
    source_id: str = ""
    source_name: str = ""
    content_source: str = ""
    id: str = ""
    project_id: str = ""
    bot_id: str = ""
    run_id: str = ""
    node_id: str = ""
    event_type: str = ""
    target_id: str = ""
    target_type: str = ""
    target_name: str = ""
    mentions: str = ""
    content: str = ""
    status: str = ""
    attempts: int = 0
    attempt: int = 0
    rework_count: int = 0
    next_attempt_at: dt.datetime | None = None
    lease_until: dt.datetime | None = None
    lease_token: str = ""
    last_error: str = ""
    created_at: dt.datetime | None = None
    sent_at: dt.datetime | None = None
    send_key: str = ""
    delivery_generation: int = 0
    send_started_at_us: int = 0
    platform_message_id: str = ""
    confirmed_by: int = 0
    confirmed_at: dt.datetime | None = None
    receipt_source: str = ""
    origin: str = ""
    origin_user_id: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.report_state != "": out['reportState'] = self.report_state
        if self.report_model != "": out['reportModel'] = self.report_model
        if self.report_error != "": out['reportError'] = self.report_error
        if self.waiting_policy != "": out['waitingPolicy'] = self.waiting_policy
        out['sourceType'] = self.source_type
        if self.source_id != "": out['sourceId'] = self.source_id
        if self.source_name != "": out['sourceName'] = self.source_name
        if self.content_source != "": out['contentSource'] = self.content_source
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['botId'] = self.bot_id
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        out['eventType'] = self.event_type
        if self.target_type != "": out['targetType'] = self.target_type
        out['targetName'] = self.target_name
        out['status'] = self.status
        out['attempts'] = self.attempts
        out['nextAttemptAt'] = _wire_time(self.next_attempt_at)
        if self.last_error != "": out['lastError'] = self.last_error
        out['createdAt'] = _wire_time(self.created_at)
        if self.sent_at is not None: out['sentAt'] = _wire_time_opt(self.sent_at)
        if self.delivery_generation != 0: out['deliveryGeneration'] = self.delivery_generation
        if self.confirmed_by != 0: out['confirmedBy'] = self.confirmed_by
        if self.confirmed_at is not None: out['confirmedAt'] = _wire_time_opt(self.confirmed_at)
        if self.receipt_source != "": out['receiptSource'] = self.receipt_source
        if self.origin != "": out['origin'] = self.origin
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NotificationDelivery:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NotificationDelivery")
        obj = cls(
            report_state=_dec_string(_get(data, 'reportState')),
            report_model=_dec_string(_get(data, 'reportModel')),
            report_error=_dec_string(_get(data, 'reportError')),
            waiting_policy=_dec_string(_get(data, 'waitingPolicy')),
            source_type=_dec_string(_get(data, 'sourceType')),
            source_id=_dec_string(_get(data, 'sourceId')),
            source_name=_dec_string(_get(data, 'sourceName')),
            content_source=_dec_string(_get(data, 'contentSource')),
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            bot_id=_dec_string(_get(data, 'botId')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            event_type=_dec_string(_get(data, 'eventType')),
            target_type=_dec_string(_get(data, 'targetType')),
            target_name=_dec_string(_get(data, 'targetName')),
            status=_dec_string(_get(data, 'status')),
            attempts=_dec_int(_get(data, 'attempts')),
            next_attempt_at=_parse_time(_get(data, 'nextAttemptAt')),
            last_error=_dec_string(_get(data, 'lastError')),
            created_at=_parse_time(_get(data, 'createdAt')),
            sent_at=_parse_time(_get(data, 'sentAt')),
            delivery_generation=_dec_int(_get(data, 'deliveryGeneration')),
            confirmed_by=_dec_int(_get(data, 'confirmedBy')),
            confirmed_at=_parse_time(_get(data, 'confirmedAt')),
            receipt_source=_dec_string(_get(data, 'receiptSource')),
            origin=_dec_string(_get(data, 'origin')),
        )
        return obj


@dataclass
class NotificationReportRequest:
    binding: NotificationBinding = field(default_factory=NotificationBinding)
    context: NotificationContext = field(default_factory=NotificationContext)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Binding'] = _wire_struct(self.binding)
        out['Context'] = _wire_struct(self.context)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> NotificationReportRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type NotificationReportRequest")
        obj = cls(
            binding=_dec_struct(NotificationBinding, _get(data, 'Binding')),
            context=_dec_struct(NotificationContext, _get(data, 'Context')),
        )
        return obj


@dataclass
class ObservabilitySpec:
    version: str = ""
    categories: list[str] = field(default_factory=list)
    phases: list[str] = field(default_factory=list)
    required_context: list[str] = field(default_factory=list)
    metric_conventions: dict[str, str] = field(default_factory=dict)
    adapters: list[AdapterDescriptor] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['version'] = self.version
        out['categories'] = list(self.categories)
        out['phases'] = list(self.phases)
        out['requiredContext'] = list(self.required_context)
        out['metricConventions'] = (dict(self.metric_conventions) if self.metric_conventions is not None else None)
        out['adapters'] = _wire_struct_list(self.adapters)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ObservabilitySpec:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ObservabilitySpec")
        obj = cls(
            version=_dec_string(_get(data, 'version')),
            categories=_dec_str_list(_get(data, 'categories')),
            phases=_dec_str_list(_get(data, 'phases')),
            required_context=_dec_str_list(_get(data, 'requiredContext')),
            metric_conventions=_dec_str_map(_get(data, 'metricConventions')),
            adapters=[_dec_struct(AdapterDescriptor, x) for x in _dec_list(_get(data, 'adapters'))],
        )
        return obj


@dataclass
class PlatformRunnerStatus:
    name: str = ""
    status: str = ""
    run_limit: int = 0
    can_edit_limit: bool = False
    cloud_pool: bool = False
    cloud_pool_online: int = 0
    load: RunnerLoad | None = None
    allow_privileged_sandbox: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['status'] = self.status
        out['runLimit'] = self.run_limit
        out['canEditLimit'] = self.can_edit_limit
        out['cloudPool'] = self.cloud_pool
        out['cloudPoolOnline'] = self.cloud_pool_online
        out['load'] = (self.load.to_wire() if self.load is not None else None)
        out['allowPrivilegedSandbox'] = self.allow_privileged_sandbox
        return out

    @classmethod
    def from_wire(cls, data: Any) -> PlatformRunnerStatus:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type PlatformRunnerStatus")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            status=_dec_string(_get(data, 'status')),
            run_limit=_dec_int(_get(data, 'runLimit')),
            can_edit_limit=_dec_bool(_get(data, 'canEditLimit')),
            cloud_pool=_dec_bool(_get(data, 'cloudPool')),
            cloud_pool_online=_dec_int(_get(data, 'cloudPoolOnline')),
            load=_dec_opt_struct(RunnerLoad, _get(data, 'load')),
            allow_privileged_sandbox=_dec_bool(_get(data, 'allowPrivilegedSandbox')),
        )
        return obj


@dataclass
class PlatformSettings:
    public_url: str = ""
    updated_by: str = ""
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.public_url != "": out['publicUrl'] = self.public_url
        if self.updated_by != "": out['updatedBy'] = self.updated_by
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> PlatformSettings:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type PlatformSettings")
        obj = cls(
            public_url=_dec_string(_get(data, 'publicUrl')),
            updated_by=_dec_string(_get(data, 'updatedBy')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class PreviewContract:
    enabled: bool = False
    kind: str = ""
    executor_id: str = ""
    model: str = ""
    source_path: str = ""
    index_file: str = ""
    spa_fallback: bool = False
    required: bool = False
    capture_shot: bool = False
    retention_sec: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['enabled'] = self.enabled
        out['kind'] = self.kind
        if self.executor_id != "": out['executorId'] = self.executor_id
        if self.model != "": out['model'] = self.model
        if self.source_path != "": out['sourcePath'] = self.source_path
        if self.index_file != "": out['indexFile'] = self.index_file
        if self.spa_fallback: out['spaFallback'] = self.spa_fallback
        if self.required: out['required'] = self.required
        if self.capture_shot: out['captureScreenshot'] = self.capture_shot
        if self.retention_sec != 0: out['retentionSec'] = self.retention_sec
        return out

    @classmethod
    def from_wire(cls, data: Any) -> PreviewContract:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type PreviewContract")
        obj = cls(
            enabled=_dec_bool(_get(data, 'enabled')),
            kind=_dec_string(_get(data, 'kind')),
            executor_id=_dec_string(_get(data, 'executorId')),
            model=_dec_string(_get(data, 'model')),
            source_path=_dec_string(_get(data, 'sourcePath')),
            index_file=_dec_string(_get(data, 'indexFile')),
            spa_fallback=_dec_bool(_get(data, 'spaFallback')),
            required=_dec_bool(_get(data, 'required')),
            capture_shot=_dec_bool(_get(data, 'captureScreenshot')),
            retention_sec=_dec_int(_get(data, 'retentionSec')),
        )
        return obj


@dataclass
class PreviewRepository:
    name: str = ""
    workspace_dir: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['workspaceDir'] = self.workspace_dir
        return out

    @classmethod
    def from_wire(cls, data: Any) -> PreviewRepository:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type PreviewRepository")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            workspace_dir=_dec_string(_get(data, 'workspaceDir')),
        )
        return obj


@dataclass
class PreviewSession:
    id: str = ""
    preview_id: str = ""
    token_hash: str = ""
    backend_url: str = ""
    expires_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    last_accessed_at: dt.datetime | None = None
    revoked_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['previewId'] = self.preview_id
        if self.backend_url != "": out['backendUrl'] = self.backend_url
        out['expiresAt'] = _wire_time(self.expires_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['lastAccessedAt'] = _wire_time(self.last_accessed_at)
        out['revokedAt'] = _wire_time(self.revoked_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> PreviewSession:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type PreviewSession")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            preview_id=_dec_string(_get(data, 'previewId')),
            backend_url=_dec_string(_get(data, 'backendUrl')),
            expires_at=_parse_time(_get(data, 'expiresAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            last_accessed_at=_parse_time(_get(data, 'lastAccessedAt')),
            revoked_at=_parse_time(_get(data, 'revokedAt')),
        )
        return obj


@dataclass
class RunEvalPolicy:
    enabled: bool = False
    version: int = 0
    threshold: int = 0
    dimensions: list[RunEvalDimension] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['enabled'] = self.enabled
        if self.version != 0: out['version'] = self.version
        out['threshold'] = self.threshold
        if self.dimensions: out['dimensions'] = _wire_struct_list(self.dimensions)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalPolicy:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalPolicy")
        obj = cls(
            enabled=_dec_bool(_get(data, 'enabled')),
            version=_dec_int(_get(data, 'version')),
            threshold=_dec_int(_get(data, 'threshold')),
            dimensions=[_dec_struct(RunEvalDimension, x) for x in _dec_list(_get(data, 'dimensions'))],
        )
        return obj


@dataclass
class Project:
    business_domain_id: str = ""
    id: str = ""
    key: str = ""
    name: str = ""
    description: str = ""
    color: str = ""
    workflow_id: str = ""
    sop_playbooks: list[SOPPlaybook] | None = None
    sop_bindings: list[IssueSOPBinding] | None = None
    default_repository_id: str = ""
    owner_id: int = 0
    members: list[ProjectMember] | None = None
    members_version: str = ""
    run_eval: RunEvalPolicy = field(default_factory=RunEvalPolicy)
    sop_detection: SOPDetectionConfig | None = None
    evolution_budget: EvoBudgetConfig | None = None
    git_token: str = ""
    git_hub_credential_configured: bool = False
    code_buddy_api_key: str = ""
    code_buddy_api_key_configured: bool = False
    code_buddy_internet_environment: str = ""
    tapd_workspace_id: str = ""
    tapd_iteration_id: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    archived_at: dt.datetime | None = None
    archived_by: int = 0
    restricted: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.business_domain_id != "": out['businessDomainId'] = self.business_domain_id
        out['id'] = self.id
        out['key'] = self.key
        out['name'] = self.name
        out['description'] = self.description
        out['color'] = self.color
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.sop_playbooks: out['sopPlaybooks'] = _wire_struct_list(self.sop_playbooks)
        if self.sop_bindings: out['sopBindings'] = _wire_struct_list(self.sop_bindings)
        if self.default_repository_id != "": out['defaultRepositoryId'] = self.default_repository_id
        if self.owner_id != 0: out['ownerId'] = self.owner_id
        if self.members: out['members'] = _wire_struct_list(self.members)
        if self.members_version != "": out['membersVersion'] = self.members_version
        out['runEval'] = _wire_struct(self.run_eval)
        if self.sop_detection is not None: out['sopDetection'] = (self.sop_detection.to_wire() if self.sop_detection is not None else None)
        if self.evolution_budget is not None: out['evolutionBudget'] = (self.evolution_budget.to_wire() if self.evolution_budget is not None else None)
        if self.tapd_workspace_id != "": out['tapdWorkspaceId'] = self.tapd_workspace_id
        if self.tapd_iteration_id != "": out['tapdIterationId'] = self.tapd_iteration_id
        if self.created_at is not None and self.created_at.year > 1: out['createdAt'] = _wire_time(self.created_at)
        if self.updated_at is not None and self.updated_at.year > 1: out['updatedAt'] = _wire_time(self.updated_at)
        if self.archived_at is not None: out['archivedAt'] = _wire_time_opt(self.archived_at)
        if self.archived_by != 0: out['archivedBy'] = self.archived_by
        if self.restricted: out['restricted'] = self.restricted
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Project:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Project")
        obj = cls(
            business_domain_id=_dec_string(_get(data, 'businessDomainId')),
            id=_dec_string(_get(data, 'id')),
            key=_dec_string(_get(data, 'key')),
            name=_dec_string(_get(data, 'name')),
            description=_dec_string(_get(data, 'description')),
            color=_dec_string(_get(data, 'color')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            sop_playbooks=_dec_opt_struct_list(SOPPlaybook, _get(data, 'sopPlaybooks')),
            sop_bindings=_dec_opt_struct_list(IssueSOPBinding, _get(data, 'sopBindings')),
            default_repository_id=_dec_string(_get(data, 'defaultRepositoryId')),
            owner_id=_dec_int(_get(data, 'ownerId')),
            members=_dec_opt_struct_list(ProjectMember, _get(data, 'members')),
            members_version=_dec_string(_get(data, 'membersVersion')),
            run_eval=_dec_struct(RunEvalPolicy, _get(data, 'runEval')),
            sop_detection=_dec_opt_struct(SOPDetectionConfig, _get(data, 'sopDetection')),
            evolution_budget=_dec_opt_struct(EvoBudgetConfig, _get(data, 'evolutionBudget')),
            tapd_workspace_id=_dec_string(_get(data, 'tapdWorkspaceId')),
            tapd_iteration_id=_dec_string(_get(data, 'tapdIterationId')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            archived_at=_parse_time(_get(data, 'archivedAt')),
            archived_by=_dec_int(_get(data, 'archivedBy')),
            restricted=_dec_bool(_get(data, 'restricted')),
        )
        return obj


@dataclass
class ProjectCredential:
    id: str = ""
    project_id: str = ""
    name: str = ""
    kind: str = ""
    variables: list[str] = field(default_factory=list)
    disabled: bool = False
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['name'] = self.name
        out['kind'] = self.kind
        out['variables'] = list(self.variables)
        out['disabled'] = self.disabled
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ProjectCredential:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ProjectCredential")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            name=_dec_string(_get(data, 'name')),
            kind=_dec_string(_get(data, 'kind')),
            variables=_dec_str_list(_get(data, 'variables')),
            disabled=_dec_bool(_get(data, 'disabled')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class ProjectCredentialInput:
    name: str = ""
    kind: str = ""
    fields: list[ProjectCredentialVariableInput] = field(default_factory=list)
    disabled: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['kind'] = self.kind
        out['fields'] = _wire_struct_list(self.fields)
        out['disabled'] = self.disabled
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ProjectCredentialInput:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ProjectCredentialInput")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            kind=_dec_string(_get(data, 'kind')),
            fields=[_dec_struct(ProjectCredentialVariableInput, x) for x in _dec_list(_get(data, 'fields'))],
            disabled=_dec_bool(_get(data, 'disabled')),
        )
        return obj


@dataclass
class ProjectCredentialVariableInput:
    name: str = ""
    previous_name: str = ""
    value: str | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        if self.previous_name != "": out['previousName'] = self.previous_name
        if self.value is not None: out['value'] = self.value
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ProjectCredentialVariableInput:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ProjectCredentialVariableInput")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            previous_name=_dec_string(_get(data, 'previousName')),
            value=_dec_opt_string(_get(data, 'value')),
        )
        return obj


@dataclass
class ProjectJoinRequest:
    id: int = 0
    project_id: str = ""
    user_id: int = 0
    role: str = ""
    reason: str = ""
    status: str = ""
    reviewer_id: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    reviewed_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['userId'] = self.user_id
        out['role'] = self.role
        if self.reason != "": out['reason'] = self.reason
        out['status'] = self.status
        if self.reviewer_id != 0: out['reviewerId'] = self.reviewer_id
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.reviewed_at is not None: out['reviewedAt'] = _wire_time_opt(self.reviewed_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ProjectJoinRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ProjectJoinRequest")
        obj = cls(
            id=_dec_int(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            user_id=_dec_int(_get(data, 'userId')),
            role=_dec_string(_get(data, 'role')),
            reason=_dec_string(_get(data, 'reason')),
            status=_dec_string(_get(data, 'status')),
            reviewer_id=_dec_int(_get(data, 'reviewerId')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            reviewed_at=_parse_time(_get(data, 'reviewedAt')),
        )
        return obj


@dataclass
class ProjectMember:
    user_id: int = 0
    role: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['userId'] = self.user_id
        out['role'] = self.role
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ProjectMember:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ProjectMember")
        obj = cls(
            user_id=_dec_int(_get(data, 'userId')),
            role=_dec_string(_get(data, 'role')),
        )
        return obj


@dataclass
class RejectRequest:
    expected: NodeDecisionExpectation | None = None
    node_id: str = ""
    target_id: str = ""
    reason: str = ""
    context: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.expected is not None: out['expected'] = (self.expected.to_wire() if self.expected is not None else None)
        out['nodeId'] = self.node_id
        out['targetId'] = self.target_id
        out['reason'] = self.reason
        if self.context != "": out['context'] = self.context
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RejectRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RejectRequest")
        obj = cls(
            expected=_dec_opt_struct(NodeDecisionExpectation, _get(data, 'expected')),
            node_id=_dec_string(_get(data, 'nodeId')),
            target_id=_dec_string(_get(data, 'targetId')),
            reason=_dec_string(_get(data, 'reason')),
            context=_dec_string(_get(data, 'context')),
        )
        return obj


@dataclass
class Repository:
    id: str = ""
    project_id: str = ""
    provider: str = ""
    name: str = ""
    gongfeng_project_id: str = ""
    web_url: str = ""
    clone_url: str = ""
    default_branch: str = ""
    local_path: str = ""
    git_token: str = ""
    git_hub_credential_configured: bool = False
    pipeline_project_id: int = 0
    pipeline_def_id: int = 0
    pipeline_url_pattern: str = ""
    integrate_branch: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    work_branch_naming: WorkBranchNaming | None = None
    preferred_sandbox_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        out['provider'] = self.provider
        out['name'] = self.name
        out['gongfengProjectId'] = self.gongfeng_project_id
        if self.web_url != "": out['webUrl'] = self.web_url
        if self.clone_url != "": out['cloneUrl'] = self.clone_url
        out['defaultBranch'] = self.default_branch
        if self.local_path != "": out['localPath'] = self.local_path
        if self.pipeline_project_id != 0: out['pipelineProjectId'] = self.pipeline_project_id
        if self.pipeline_def_id != 0: out['pipelineDefId'] = self.pipeline_def_id
        if self.pipeline_url_pattern != "": out['pipelineUrlPattern'] = self.pipeline_url_pattern
        if self.integrate_branch != "": out['integrateBranch'] = self.integrate_branch
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.work_branch_naming is not None: out['workBranchNaming'] = (self.work_branch_naming.to_wire() if self.work_branch_naming is not None else None)
        if self.preferred_sandbox_id != "": out['preferredSandboxId'] = self.preferred_sandbox_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Repository:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Repository")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            provider=_dec_string(_get(data, 'provider')),
            name=_dec_string(_get(data, 'name')),
            gongfeng_project_id=_dec_string(_get(data, 'gongfengProjectId')),
            web_url=_dec_string(_get(data, 'webUrl')),
            clone_url=_dec_string(_get(data, 'cloneUrl')),
            default_branch=_dec_string(_get(data, 'defaultBranch')),
            local_path=_dec_string(_get(data, 'localPath')),
            pipeline_project_id=_dec_int(_get(data, 'pipelineProjectId')),
            pipeline_def_id=_dec_int(_get(data, 'pipelineDefId')),
            pipeline_url_pattern=_dec_string(_get(data, 'pipelineUrlPattern')),
            integrate_branch=_dec_string(_get(data, 'integrateBranch')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            work_branch_naming=_dec_opt_struct(WorkBranchNaming, _get(data, 'workBranchNaming')),
            preferred_sandbox_id=_dec_string(_get(data, 'preferredSandboxId')),
        )
        return obj


@dataclass
class RepositoryContext:
    repository_id: str = ""
    provider: str = ""
    name: str = ""
    gongfeng_project_id: str = ""
    web_url: str = ""
    clone_url: str = ""
    base_branch: str = ""
    work_branch: str = ""
    require_existing_work_branch: bool = False
    default_branch: str = ""
    integrate_branch: str = ""
    integration_reworks: int = 0
    local_path: str = ""
    pipeline_project_id: int = 0
    pipeline_def_id: int = 0
    pipeline_url_pattern: str = ""
    align_only: bool = False
    create_new_work_branch: bool = False
    read_only: bool = False
    workspace_dir: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['repositoryId'] = self.repository_id
        out['provider'] = self.provider
        out['name'] = self.name
        if self.gongfeng_project_id != "": out['gongfengProjectId'] = self.gongfeng_project_id
        if self.web_url != "": out['webUrl'] = self.web_url
        if self.clone_url != "": out['cloneUrl'] = self.clone_url
        out['baseBranch'] = self.base_branch
        if self.work_branch != "": out['workBranch'] = self.work_branch
        if self.require_existing_work_branch: out['requireExistingWorkBranch'] = self.require_existing_work_branch
        if self.default_branch != "": out['defaultBranch'] = self.default_branch
        if self.integrate_branch != "": out['integrateBranch'] = self.integrate_branch
        if self.integration_reworks != 0: out['integrationReworks'] = self.integration_reworks
        if self.local_path != "": out['localPath'] = self.local_path
        if self.pipeline_project_id != 0: out['pipelineProjectId'] = self.pipeline_project_id
        if self.pipeline_def_id != 0: out['pipelineDefId'] = self.pipeline_def_id
        if self.pipeline_url_pattern != "": out['pipelineUrlPattern'] = self.pipeline_url_pattern
        if self.align_only: out['alignOnly'] = self.align_only
        if self.create_new_work_branch: out['createNewWorkBranch'] = self.create_new_work_branch
        if self.read_only: out['readOnly'] = self.read_only
        if self.workspace_dir != "": out['workspaceDir'] = self.workspace_dir
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RepositoryContext:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RepositoryContext")
        obj = cls(
            repository_id=_dec_string(_get(data, 'repositoryId')),
            provider=_dec_string(_get(data, 'provider')),
            name=_dec_string(_get(data, 'name')),
            gongfeng_project_id=_dec_string(_get(data, 'gongfengProjectId')),
            web_url=_dec_string(_get(data, 'webUrl')),
            clone_url=_dec_string(_get(data, 'cloneUrl')),
            base_branch=_dec_string(_get(data, 'baseBranch')),
            work_branch=_dec_string(_get(data, 'workBranch')),
            require_existing_work_branch=_dec_bool(_get(data, 'requireExistingWorkBranch')),
            default_branch=_dec_string(_get(data, 'defaultBranch')),
            integrate_branch=_dec_string(_get(data, 'integrateBranch')),
            integration_reworks=_dec_int(_get(data, 'integrationReworks')),
            local_path=_dec_string(_get(data, 'localPath')),
            pipeline_project_id=_dec_int(_get(data, 'pipelineProjectId')),
            pipeline_def_id=_dec_int(_get(data, 'pipelineDefId')),
            pipeline_url_pattern=_dec_string(_get(data, 'pipelineUrlPattern')),
            align_only=_dec_bool(_get(data, 'alignOnly')),
            create_new_work_branch=_dec_bool(_get(data, 'createNewWorkBranch')),
            read_only=_dec_bool(_get(data, 'readOnly')),
            workspace_dir=_dec_string(_get(data, 'workspaceDir')),
        )
        return obj


@dataclass
class RepositoryPreviewBuild:
    source_path: str = ""
    index_file: str = ""
    repositories: list[PreviewRepository] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['sourcePath'] = self.source_path
        out['indexFile'] = self.index_file
        out['repositories'] = _wire_struct_list(self.repositories)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RepositoryPreviewBuild:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RepositoryPreviewBuild")
        obj = cls(
            source_path=_dec_string(_get(data, 'sourcePath')),
            index_file=_dec_string(_get(data, 'indexFile')),
            repositories=[_dec_struct(PreviewRepository, x) for x in _dec_list(_get(data, 'repositories'))],
        )
        return obj


@dataclass
class RequirementBranch:
    repository: str = ""
    web_url: str = ""
    base_branch: str = ""
    work_branch: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['repository'] = self.repository
        if self.web_url != "": out['webUrl'] = self.web_url
        if self.base_branch != "": out['baseBranch'] = self.base_branch
        if self.work_branch != "": out['workBranch'] = self.work_branch
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementBranch:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementBranch")
        obj = cls(
            repository=_dec_string(_get(data, 'repository')),
            web_url=_dec_string(_get(data, 'webUrl')),
            base_branch=_dec_string(_get(data, 'baseBranch')),
            work_branch=_dec_string(_get(data, 'workBranch')),
        )
        return obj


@dataclass
class RequirementConversation:
    session_id: str = ""
    available: bool = False
    branches: list[RequirementBranch] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.session_id != "": out['sessionId'] = self.session_id
        out['available'] = self.available
        if self.branches: out['branches'] = _wire_struct_list(self.branches)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementConversation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementConversation")
        obj = cls(
            session_id=_dec_string(_get(data, 'sessionId')),
            available=_dec_bool(_get(data, 'available')),
            branches=[_dec_struct(RequirementBranch, x) for x in _dec_list(_get(data, 'branches'))],
        )
        return obj


@dataclass
class RequirementLane:
    binding_id: str = ""
    lane: str = ""
    label: str = ""
    workflow_id: str = ""
    workflow_name: str = ""
    latest_run_id: str = ""
    latest_task_id: str = ""
    status: str = ""
    started: bool = False
    run_count: int = 0
    failed_runs: int = 0
    tokens: int = 0
    cost_usd: float = 0
    execution_duration_ms: int = 0
    assignee_user_id: int = 0
    order: int = 0
    depends_on: list[str] = field(default_factory=list)
    handoff: list[str] = field(default_factory=list)
    orphan: bool = False
    stages: list[RequirementNodeStage] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.binding_id != "": out['bindingId'] = self.binding_id
        out['lane'] = self.lane
        out['label'] = self.label
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.workflow_name != "": out['workflowName'] = self.workflow_name
        if self.latest_run_id != "": out['latestRunId'] = self.latest_run_id
        if self.latest_task_id != "": out['latestTaskId'] = self.latest_task_id
        out['status'] = self.status
        out['started'] = self.started
        out['runCount'] = self.run_count
        out['failedRuns'] = self.failed_runs
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['executionDurationMs'] = self.execution_duration_ms
        if self.assignee_user_id != 0: out['assigneeUserId'] = self.assignee_user_id
        if self.order != 0: out['order'] = self.order
        if self.depends_on: out['dependsOn'] = list(self.depends_on)
        if self.handoff: out['handoff'] = list(self.handoff)
        if self.orphan: out['orphan'] = self.orphan
        if self.stages: out['stages'] = _wire_struct_list(self.stages)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementLane:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementLane")
        obj = cls(
            binding_id=_dec_string(_get(data, 'bindingId')),
            lane=_dec_string(_get(data, 'lane')),
            label=_dec_string(_get(data, 'label')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            latest_run_id=_dec_string(_get(data, 'latestRunId')),
            latest_task_id=_dec_string(_get(data, 'latestTaskId')),
            status=_dec_string(_get(data, 'status')),
            started=_dec_bool(_get(data, 'started')),
            run_count=_dec_int(_get(data, 'runCount')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            execution_duration_ms=_dec_int(_get(data, 'executionDurationMs')),
            assignee_user_id=_dec_int(_get(data, 'assigneeUserId')),
            order=_dec_int(_get(data, 'order')),
            depends_on=_dec_str_list(_get(data, 'dependsOn')),
            handoff=_dec_str_list(_get(data, 'handoff')),
            orphan=_dec_bool(_get(data, 'orphan')),
            stages=[_dec_struct(RequirementNodeStage, x) for x in _dec_list(_get(data, 'stages'))],
        )
        return obj


@dataclass
class RequirementNodeStage:
    node_id: str = ""
    name: str = ""
    status: str = ""
    duration_ms: int = 0
    child_run_id: str = ""
    children: list[RequirementNodeStage] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['nodeId'] = self.node_id
        out['name'] = self.name
        out['status'] = self.status
        if self.duration_ms != 0: out['durationMs'] = self.duration_ms
        if self.child_run_id != "": out['childRunId'] = self.child_run_id
        if self.children: out['children'] = _wire_struct_list(self.children)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementNodeStage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementNodeStage")
        obj = cls(
            node_id=_dec_string(_get(data, 'nodeId')),
            name=_dec_string(_get(data, 'name')),
            status=_dec_string(_get(data, 'status')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            child_run_id=_dec_string(_get(data, 'childRunId')),
            children=[_dec_struct(RequirementNodeStage, x) for x in _dec_list(_get(data, 'children'))],
        )
        return obj


@dataclass
class RequirementOverall:
    run_count: int = 0
    failed_runs: int = 0
    succeeded_lanes: int = 0
    active_lanes: int = 0
    tokens: int = 0
    cost_usd: float = 0
    cost_known: bool = False
    execution_duration_ms: int = 0
    cycle_duration_ms: int = 0
    first_run_at: dt.datetime | None = None
    last_run_at: dt.datetime | None = None
    status: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runCount'] = self.run_count
        out['failedRuns'] = self.failed_runs
        out['succeededLanes'] = self.succeeded_lanes
        out['activeLanes'] = self.active_lanes
        out['tokens'] = self.tokens
        out['costUsd'] = self.cost_usd
        out['costKnown'] = self.cost_known
        out['executionDurationMs'] = self.execution_duration_ms
        out['cycleDurationMs'] = self.cycle_duration_ms
        out['firstRunAt'] = _wire_time(self.first_run_at)
        out['lastRunAt'] = _wire_time(self.last_run_at)
        out['status'] = self.status
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementOverall:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementOverall")
        obj = cls(
            run_count=_dec_int(_get(data, 'runCount')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            succeeded_lanes=_dec_int(_get(data, 'succeededLanes')),
            active_lanes=_dec_int(_get(data, 'activeLanes')),
            tokens=_dec_int(_get(data, 'tokens')),
            cost_usd=_dec_float(_get(data, 'costUsd')),
            cost_known=_dec_bool(_get(data, 'costKnown')),
            execution_duration_ms=_dec_int(_get(data, 'executionDurationMs')),
            cycle_duration_ms=_dec_int(_get(data, 'cycleDurationMs')),
            first_run_at=_parse_time(_get(data, 'firstRunAt')),
            last_run_at=_parse_time(_get(data, 'lastRunAt')),
            status=_dec_string(_get(data, 'status')),
        )
        return obj


@dataclass
class RequirementSnapshot:
    issue: Issue = field(default_factory=Issue)
    overall: RequirementOverall = field(default_factory=RequirementOverall)
    lanes: list[RequirementLane] = field(default_factory=list)
    stages: list[RequirementStage] = field(default_factory=list)
    conversation: RequirementConversation | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['issue'] = _wire_struct(self.issue)
        out['overall'] = _wire_struct(self.overall)
        out['lanes'] = _wire_struct_list(self.lanes)
        out['stages'] = _wire_struct_list(self.stages)
        if self.conversation is not None: out['conversation'] = (self.conversation.to_wire() if self.conversation is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementSnapshot:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementSnapshot")
        obj = cls(
            issue=_dec_struct(Issue, _get(data, 'issue')),
            overall=_dec_struct(RequirementOverall, _get(data, 'overall')),
            lanes=[_dec_struct(RequirementLane, x) for x in _dec_list(_get(data, 'lanes'))],
            stages=[_dec_struct(RequirementStage, x) for x in _dec_list(_get(data, 'stages'))],
            conversation=_dec_opt_struct(RequirementConversation, _get(data, 'conversation')),
        )
        return obj


@dataclass
class RequirementSpace:
    id: str = ""
    project_id: str = ""
    issue_id: str = ""
    summary: str = ""
    pinned: bool = False
    lane_inputs: dict[str, list[ArtifactRef]] = field(default_factory=dict)
    created_by: int = 0
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['projectId'] = self.project_id
        if self.issue_id != "": out['issueId'] = self.issue_id
        if self.summary != "": out['summary'] = self.summary
        if self.pinned: out['pinned'] = self.pinned
        if self.lane_inputs: out['laneInputs'] = ({k: _wire_struct_list(vs) for k, vs in self.lane_inputs.items()} if self.lane_inputs is not None else None)
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementSpace:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementSpace")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
            issue_id=_dec_string(_get(data, 'issueId')),
            summary=_dec_string(_get(data, 'summary')),
            pinned=_dec_bool(_get(data, 'pinned')),
            lane_inputs=_dec_struct_list_map(ArtifactRef, _get(data, 'laneInputs')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class RequirementStage:
    key: str = ""
    label: str = ""
    status: str = ""
    hint: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['key'] = self.key
        out['label'] = self.label
        out['status'] = self.status
        if self.hint != "": out['hint'] = self.hint
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RequirementStage:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RequirementStage")
        obj = cls(
            key=_dec_string(_get(data, 'key')),
            label=_dec_string(_get(data, 'label')),
            status=_dec_string(_get(data, 'status')),
            hint=_dec_string(_get(data, 'hint')),
        )
        return obj


@dataclass
class RouteDecision:
    values: list[str] = field(default_factory=list)
    selected_edges: dict[str, bool] = field(default_factory=dict)
    edge_key_version: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if len(self.values) > 0: out['values'] = list(self.values)
        out['selectedEdges'] = (dict(self.selected_edges) if self.selected_edges is not None else None)
        if self.edge_key_version != 0: out['edgeKeyVersion'] = self.edge_key_version
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RouteDecision:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RouteDecision")
        obj = cls(
            values=_dec_route_values(_get(data, 'values')),
            selected_edges=_dec_bool_map(_get(data, 'selectedEdges')),
            edge_key_version=_dec_int(_get(data, 'edgeKeyVersion')),
        )
        return obj


@dataclass
class RuleDefinition:
    id: str = ""
    name: str = ""
    project_id: str = ""
    shared: bool = False
    description: str = ""
    content: str = ""
    priority: int = 0
    global_: bool = False
    workflow_ids: list[str] = field(default_factory=list)
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        out['description'] = self.description
        out['content'] = self.content
        out['priority'] = self.priority
        if self.global_: out['global'] = self.global_
        if self.workflow_ids: out['workflowIds'] = list(self.workflow_ids)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RuleDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RuleDefinition")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            description=_dec_string(_get(data, 'description')),
            content=_dec_string(_get(data, 'content')),
            priority=_dec_int(_get(data, 'priority')),
            global_=_dec_bool(_get(data, 'global')),
            workflow_ids=_dec_str_list(_get(data, 'workflowIds')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class WorkflowDefinition:
    group_sop_handoff: GroupSOPHandoff | None = None
    group_completion: GroupCompletion | None = None
    group_members: list[str] = field(default_factory=list)
    sop_checkpoint: SOPCheckpoint | None = None
    group_history: list[GroupTaskHistory] = field(default_factory=list)
    group_plan: list[GroupPlanItem] = field(default_factory=list)
    collaboration_mode: str = ""
    task_title: str = ""
    notifications: list[NotificationBinding] = field(default_factory=list)
    id: str = ""
    name: str = ""
    version: int = 0
    revision: int = 0
    published_revision: int = 0
    status: str = ""
    project_id: str = ""
    shared: bool = False
    sharing: WorkflowSharing | None = None
    owner: str = ""
    tags: list[str] = field(default_factory=list)
    description: str = ""
    sandbox_profile_id: str = ""
    auto_select_sandbox: bool = False
    browser_verification: bool = False
    project_credential_ids: list[str] = field(default_factory=list)
    metric_category: str = ""
    sop_lane: str = ""
    generic: bool = False
    source_template_version: int = 0
    requirements: list[WorkflowRequirement] = field(default_factory=list)
    sandbox_snapshot: RunnerSandboxSpec | None = None
    preview: PreviewContract | None = None
    nodes: list[WorkflowNode] = field(default_factory=list)
    edges: list[WorkflowEdge] = field(default_factory=list)
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    executor_defaults: dict[str, AssistantDefaults] = field(default_factory=dict)
    routing_role_fingerprints: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.group_sop_handoff is not None: out['groupSopHandoff'] = (self.group_sop_handoff.to_wire() if self.group_sop_handoff is not None else None)
        if self.group_completion is not None: out['groupCompletion'] = (self.group_completion.to_wire() if self.group_completion is not None else None)
        if self.group_members: out['groupMembers'] = list(self.group_members)
        if self.sop_checkpoint is not None: out['sopCheckpoint'] = (self.sop_checkpoint.to_wire() if self.sop_checkpoint is not None else None)
        if self.group_history: out['groupHistory'] = _wire_struct_list(self.group_history)
        if self.group_plan: out['groupPlan'] = _wire_struct_list(self.group_plan)
        if self.collaboration_mode != "": out['collaborationMode'] = self.collaboration_mode
        if self.task_title != "": out['taskTitle'] = self.task_title
        if self.notifications: out['notifications'] = _wire_struct_list(self.notifications)
        out['id'] = self.id
        out['name'] = self.name
        out['version'] = self.version
        out['revision'] = self.revision
        if self.published_revision != 0: out['publishedRevision'] = self.published_revision
        out['status'] = self.status
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        if self.sharing is not None: out['sharing'] = (self.sharing.to_wire() if self.sharing is not None else None)
        if self.owner != "": out['owner'] = self.owner
        if self.tags: out['tags'] = list(self.tags)
        out['description'] = self.description
        out['sandboxProfileId'] = self.sandbox_profile_id
        if self.auto_select_sandbox: out['autoSelectSandbox'] = self.auto_select_sandbox
        if self.browser_verification: out['browserVerification'] = self.browser_verification
        if self.project_credential_ids: out['projectCredentialIds'] = list(self.project_credential_ids)
        if self.metric_category != "": out['metricCategory'] = self.metric_category
        if self.sop_lane != "": out['sopLane'] = self.sop_lane
        if self.generic: out['generic'] = self.generic
        if self.source_template_version != 0: out['sourceTemplateVersion'] = self.source_template_version
        if self.requirements: out['requirements'] = _wire_struct_list(self.requirements)
        if self.sandbox_snapshot is not None: out['sandboxSnapshot'] = (self.sandbox_snapshot.to_wire() if self.sandbox_snapshot is not None else None)
        if self.preview is not None: out['preview'] = (self.preview.to_wire() if self.preview is not None else None)
        out['nodes'] = _wire_struct_list(self.nodes)
        out['edges'] = _wire_struct_list(self.edges)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.executor_defaults: out['executorDefaults'] = ({k: _wire_struct(vs) for k, vs in self.executor_defaults.items()} if self.executor_defaults is not None else None)
        if self.routing_role_fingerprints: out['routingRoleFingerprints'] = (dict(self.routing_role_fingerprints) if self.routing_role_fingerprints is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowDefinition")
        obj = cls(
            group_sop_handoff=_dec_opt_struct(GroupSOPHandoff, _get(data, 'groupSopHandoff')),
            group_completion=_dec_opt_struct(GroupCompletion, _get(data, 'groupCompletion')),
            group_members=_dec_str_list(_get(data, 'groupMembers')),
            sop_checkpoint=_dec_opt_struct(SOPCheckpoint, _get(data, 'sopCheckpoint')),
            group_history=[_dec_struct(GroupTaskHistory, x) for x in _dec_list(_get(data, 'groupHistory'))],
            group_plan=[_dec_struct(GroupPlanItem, x) for x in _dec_list(_get(data, 'groupPlan'))],
            collaboration_mode=_dec_string(_get(data, 'collaborationMode')),
            task_title=_dec_string(_get(data, 'taskTitle')),
            notifications=[_dec_struct(NotificationBinding, x) for x in _dec_list(_get(data, 'notifications'))],
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            version=_dec_int(_get(data, 'version')),
            revision=_dec_int(_get(data, 'revision')),
            published_revision=_dec_int(_get(data, 'publishedRevision')),
            status=_dec_string(_get(data, 'status')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            sharing=_dec_opt_struct(WorkflowSharing, _get(data, 'sharing')),
            owner=_dec_string(_get(data, 'owner')),
            tags=_dec_str_list(_get(data, 'tags')),
            description=_dec_string(_get(data, 'description')),
            sandbox_profile_id=_dec_string(_get(data, 'sandboxProfileId')),
            auto_select_sandbox=_dec_bool(_get(data, 'autoSelectSandbox')),
            browser_verification=_dec_bool(_get(data, 'browserVerification')),
            project_credential_ids=_dec_str_list(_get(data, 'projectCredentialIds')),
            metric_category=_dec_string(_get(data, 'metricCategory')),
            sop_lane=_dec_string(_get(data, 'sopLane')),
            generic=_dec_bool(_get(data, 'generic')),
            source_template_version=_dec_int(_get(data, 'sourceTemplateVersion')),
            requirements=[_dec_struct(WorkflowRequirement, x) for x in _dec_list(_get(data, 'requirements'))],
            sandbox_snapshot=_dec_opt_struct(RunnerSandboxSpec, _get(data, 'sandboxSnapshot')),
            preview=_dec_opt_struct(PreviewContract, _get(data, 'preview')),
            nodes=[_dec_struct(WorkflowNode, x) for x in _dec_list(_get(data, 'nodes'))],
            edges=[_dec_struct(WorkflowEdge, x) for x in _dec_list(_get(data, 'edges'))],
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            executor_defaults=_dec_struct_map(AssistantDefaults, _get(data, 'executorDefaults')),
            routing_role_fingerprints=_dec_str_map(_get(data, 'routingRoleFingerprints')),
        )
        raw_nodes = _get(data, "nodes") if isinstance(data, dict) else None
        legacy_profile = ""
        if isinstance(raw_nodes, list):
            for idx, raw_node in enumerate(raw_nodes):
                if idx >= len(obj.nodes) or not isinstance(raw_node, dict):
                    continue
                node = obj.nodes[idx]
                raw_flag = _get(raw_node, "runOnWorkspaceRebuild")
                if raw_flag is not None:
                    node.run_on_workspace_rebuild = _dec_bool(raw_flag)
                else:
                    preparation = _dec_string(_get(raw_node, "workspacePreparation"))
                    if preparation in ("environment", "code"):
                        node.run_on_workspace_rebuild = True
                profile = _dec_string(_get(raw_node, "sandboxProfileId")).strip()
                if not profile:
                    continue
                if legacy_profile and profile != legacy_profile:
                    raise _JSONDecodeError(
                        f"workflow {_go_quote(obj.id)} has conflicting legacy node sandbox profiles "
                        f"{_go_quote(legacy_profile)} and {_go_quote(profile)}"
                    )
                legacy_profile = profile
        if not obj.sandbox_profile_id:
            obj.sandbox_profile_id = legacy_profile
        elif legacy_profile and obj.sandbox_profile_id != legacy_profile:
            raise _JSONDecodeError(
                f"workflow {_go_quote(obj.id)} sandbox profile {_go_quote(obj.sandbox_profile_id)} "
                f"conflicts with legacy node profile {_go_quote(legacy_profile)}"
            )
        return obj


@dataclass
class Run:
    kind: str = ""
    id: str = ""
    workflow_id: str = ""
    workflow_snapshot: WorkflowDefinition = field(default_factory=WorkflowDefinition)
    sandbox_id: str = ""
    owner_instance_id: str = ""
    lease_until: dt.datetime | None = None
    generation: int = 0
    workspace_host: str = ""
    workspace_editor_id: int = 0
    workspace_edit_until: dt.datetime | None = None
    workspace_root: str = ""
    workspace_cleaned_at: dt.datetime | None = None
    workspace_cleanup_not_before: dt.datetime | None = None
    status: str = ""
    admission_state: str = ""
    queue_entered_at: dt.datetime | None = None
    concurrency_exempt: bool = False
    cancel_requested: bool = False
    pause_requested: bool = False
    input: str = ""
    repository: RepositoryContext = field(default_factory=RepositoryContext)
    repositories: list[RepositoryContext] = field(default_factory=list)
    execution_context: TelemetryContext = field(default_factory=TelemetryContext)
    nodes: dict[str, NodeRun | None] = field(default_factory=dict)
    events: list[RunEvent] = field(default_factory=list)
    telemetry: list[TelemetryEvent] = field(default_factory=list)
    telemetry_sequence: int = 0
    logs: list[LogRecord] = field(default_factory=list)
    log_sequence: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    tool_calls: int = 0
    artifacts: list[Artifact] = field(default_factory=list)
    artifact_count: int = 0
    human_context: str = ""
    timing: RunTiming | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    revision: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.kind != "": out['kind'] = self.kind
        out['id'] = self.id
        out['workflowId'] = self.workflow_id
        out['workflowSnapshot'] = _wire_struct(self.workflow_snapshot)
        if self.sandbox_id != "": out['sandboxId'] = self.sandbox_id
        if self.owner_instance_id != "": out['ownerInstanceId'] = self.owner_instance_id
        out['leaseUntil'] = _wire_time(self.lease_until)
        if self.generation != 0: out['executionGeneration'] = self.generation
        if self.workspace_host != "": out['workspaceHost'] = self.workspace_host
        if self.workspace_editor_id != 0: out['workspaceEditorId'] = self.workspace_editor_id
        out['workspaceEditUntil'] = _wire_time(self.workspace_edit_until)
        if self.workspace_root != "": out['workspaceRoot'] = self.workspace_root
        out['workspaceCleanedAt'] = _wire_time(self.workspace_cleaned_at)
        out['workspaceCleanupNotBefore'] = _wire_time(self.workspace_cleanup_not_before)
        out['status'] = self.status
        if self.admission_state != "": out['admissionState'] = self.admission_state
        out['queueEnteredAt'] = _wire_time(self.queue_entered_at)
        if self.concurrency_exempt: out['concurrencyExempt'] = self.concurrency_exempt
        out['cancelRequested'] = self.cancel_requested
        out['pauseRequested'] = self.pause_requested
        out['input'] = self.input
        out['repository'] = _wire_struct(self.repository)
        if self.repositories: out['repositories'] = _wire_struct_list(self.repositories)
        out['executionContext'] = _wire_struct(self.execution_context)
        out['nodes'] = ({k: (vs.to_wire() if vs is not None else None) for k, vs in self.nodes.items()} if self.nodes is not None else None)
        out['events'] = _wire_struct_list(self.events)
        if self.telemetry: out['telemetry'] = _wire_struct_list(self.telemetry)
        out['telemetrySequence'] = self.telemetry_sequence
        if self.logs: out['logs'] = _wire_struct_list(self.logs)
        out['logSequence'] = self.log_sequence
        out['usage'] = _wire_struct(self.usage)
        out['toolCalls'] = self.tool_calls
        if self.artifacts: out['artifacts'] = _wire_struct_list(self.artifacts)
        if self.artifact_count != 0: out['artifactCount'] = self.artifact_count
        if self.human_context != "": out['humanContext'] = self.human_context
        if self.timing is not None: out['timing'] = (self.timing.to_wire() if self.timing is not None else None)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        out['revision'] = self.revision
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Run:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Run")
        obj = cls(
            kind=_dec_string(_get(data, 'kind')),
            id=_dec_string(_get(data, 'id')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_snapshot=_dec_struct(WorkflowDefinition, _get(data, 'workflowSnapshot')),
            sandbox_id=_dec_string(_get(data, 'sandboxId')),
            owner_instance_id=_dec_string(_get(data, 'ownerInstanceId')),
            lease_until=_parse_time(_get(data, 'leaseUntil')),
            generation=_dec_int(_get(data, 'executionGeneration')),
            workspace_host=_dec_string(_get(data, 'workspaceHost')),
            workspace_editor_id=_dec_int(_get(data, 'workspaceEditorId')),
            workspace_edit_until=_parse_time(_get(data, 'workspaceEditUntil')),
            workspace_root=_dec_string(_get(data, 'workspaceRoot')),
            workspace_cleaned_at=_parse_time(_get(data, 'workspaceCleanedAt')),
            workspace_cleanup_not_before=_parse_time(_get(data, 'workspaceCleanupNotBefore')),
            status=_dec_string(_get(data, 'status')),
            admission_state=_dec_string(_get(data, 'admissionState')),
            queue_entered_at=_parse_time(_get(data, 'queueEnteredAt')),
            concurrency_exempt=_dec_bool(_get(data, 'concurrencyExempt')),
            cancel_requested=_dec_bool(_get(data, 'cancelRequested')),
            pause_requested=_dec_bool(_get(data, 'pauseRequested')),
            input=_dec_string(_get(data, 'input')),
            repository=_dec_struct(RepositoryContext, _get(data, 'repository')),
            repositories=[_dec_struct(RepositoryContext, x) for x in _dec_list(_get(data, 'repositories'))],
            execution_context=_dec_struct(TelemetryContext, _get(data, 'executionContext')),
            nodes=_dec_struct_map(NodeRun, _get(data, 'nodes'), pointer=True),
            events=[_dec_struct(RunEvent, x) for x in _dec_list(_get(data, 'events'))],
            telemetry=[_dec_struct(TelemetryEvent, x) for x in _dec_list(_get(data, 'telemetry'))],
            telemetry_sequence=_dec_int(_get(data, 'telemetrySequence')),
            logs=[_dec_struct(LogRecord, x) for x in _dec_list(_get(data, 'logs'))],
            log_sequence=_dec_int(_get(data, 'logSequence')),
            usage=_dec_struct(TokenUsage, _get(data, 'usage')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            artifacts=[_dec_struct(Artifact, x) for x in _dec_list(_get(data, 'artifacts'))],
            artifact_count=_dec_int(_get(data, 'artifactCount')),
            human_context=_dec_string(_get(data, 'humanContext')),
            timing=_dec_opt_struct(RunTiming, _get(data, 'timing')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            revision=_dec_int(_get(data, 'revision')),
        )
        if obj.sandbox_id != "":
            return obj
        for node in obj.nodes.values():
            if node is None or not node.sandbox_id.strip():
                continue
            if obj.sandbox_id != "" and obj.sandbox_id != node.sandbox_id:
                raise _JSONDecodeError(
                    f"run {_go_quote(obj.id)} has conflicting legacy node sandbox ids "
                    f"{_go_quote(obj.sandbox_id)} and {_go_quote(node.sandbox_id)}"
                )
            obj.sandbox_id = node.sandbox_id
        return obj


@dataclass
class RunAssetPin:
    run_id: str = ""
    asset_kind: str = ""
    asset_id: str = ""
    version: int = 0
    hash: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runId'] = self.run_id
        out['assetKind'] = self.asset_kind
        out['assetId'] = self.asset_id
        if self.version != 0: out['version'] = self.version
        out['hash'] = self.hash
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunAssetPin:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunAssetPin")
        obj = cls(
            run_id=_dec_string(_get(data, 'runId')),
            asset_kind=_dec_string(_get(data, 'assetKind')),
            asset_id=_dec_string(_get(data, 'assetId')),
            version=_dec_int(_get(data, 'version')),
            hash=_dec_string(_get(data, 'hash')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class RunEvalCatalog:
    workflow_id: str = ""
    generic: bool = False
    nodes: list[RunEvalCatalogNode] = field(default_factory=list)
    agents: list[RunEvalCatalogAgent] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.generic: out['generic'] = self.generic
        if self.nodes: out['nodes'] = _wire_struct_list(self.nodes)
        if self.agents: out['agents'] = _wire_struct_list(self.agents)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalCatalog:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalCatalog")
        obj = cls(
            workflow_id=_dec_string(_get(data, 'workflowId')),
            generic=_dec_bool(_get(data, 'generic')),
            nodes=[_dec_struct(RunEvalCatalogNode, x) for x in _dec_list(_get(data, 'nodes'))],
            agents=[_dec_struct(RunEvalCatalogAgent, x) for x in _dec_list(_get(data, 'agents'))],
        )
        return obj


@dataclass
class RunEvalCatalogAgent:
    id: str = ""
    name: str = ""
    project_id: str = ""
    shared: bool = False
    prompt: str = ""
    verification: list[VerificationGate] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        if self.prompt != "": out['prompt'] = self.prompt
        if self.verification: out['verification'] = _wire_struct_list(self.verification)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalCatalogAgent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalCatalogAgent")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            prompt=_dec_string(_get(data, 'prompt')),
            verification=[_dec_struct(VerificationGate, x) for x in _dec_list(_get(data, 'verification'))],
        )
        return obj


@dataclass
class RunEvalCatalogNode:
    id: str = ""
    name: str = ""
    type: str = ""
    agent_id: str = ""
    max_attempts: int = 0
    max_reworks: int = 0
    on_failure: str = ""
    retry_strategy: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['type'] = self.type
        if self.agent_id != "": out['agentId'] = self.agent_id
        out['maxAttempts'] = self.max_attempts
        out['maxReworks'] = self.max_reworks
        if self.on_failure != "": out['onFailure'] = self.on_failure
        if self.retry_strategy != "": out['retryStrategy'] = self.retry_strategy
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalCatalogNode:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalCatalogNode")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            type=_dec_string(_get(data, 'type')),
            agent_id=_dec_string(_get(data, 'agentId')),
            max_attempts=_dec_int(_get(data, 'maxAttempts')),
            max_reworks=_dec_int(_get(data, 'maxReworks')),
            on_failure=_dec_string(_get(data, 'onFailure')),
            retry_strategy=_dec_string(_get(data, 'retryStrategy')),
        )
        return obj


@dataclass
class RunEvalDigestEvent:
    sequence: int = 0
    time: str = ""
    node_id: str = ""
    category: str = ""
    name: str = ""
    phase: str = ""
    tool: str = ""
    message: str = ""
    error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['seq'] = self.sequence
        if self.time != "": out['ts'] = self.time
        if self.node_id != "": out['nodeId'] = self.node_id
        out['category'] = self.category
        out['name'] = self.name
        if self.phase != "": out['phase'] = self.phase
        if self.tool != "": out['tool'] = self.tool
        if self.message != "": out['message'] = self.message
        if self.error != "": out['error'] = self.error
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalDigestEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalDigestEvent")
        obj = cls(
            sequence=_dec_int(_get(data, 'seq')),
            time=_dec_string(_get(data, 'ts')),
            node_id=_dec_string(_get(data, 'nodeId')),
            category=_dec_string(_get(data, 'category')),
            name=_dec_string(_get(data, 'name')),
            phase=_dec_string(_get(data, 'phase')),
            tool=_dec_string(_get(data, 'tool')),
            message=_dec_string(_get(data, 'message')),
            error=_dec_string(_get(data, 'error')),
        )
        return obj


@dataclass
class RunEvalDimension:
    id: str = ""
    name: str = ""
    question: str = ""
    weight: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['question'] = self.question
        out['weight'] = self.weight
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalDimension:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalDimension")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            question=_dec_string(_get(data, 'question')),
            weight=_dec_int(_get(data, 'weight')),
        )
        return obj


@dataclass
class RunEvalErrorFact:
    node_id: str = ""
    text: str = ""
    count: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.node_id != "": out['nodeId'] = self.node_id
        out['text'] = self.text
        out['count'] = self.count
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalErrorFact:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalErrorFact")
        obj = cls(
            node_id=_dec_string(_get(data, 'nodeId')),
            text=_dec_string(_get(data, 'text')),
            count=_dec_int(_get(data, 'count')),
        )
        return obj


@dataclass
class RunEvalFacts:
    run_id: str = ""
    workflow_id: str = ""
    workflow_name: str = ""
    status: str = ""
    input: str = ""
    project_id: str = ""
    wall_duration_ms: int = 0
    exec_duration_ms: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    tool_calls: int = 0
    artifact_count: int = 0
    event_count: int = 0
    telemetry_count: int = 0
    nodes: list[RunEvalNodeFact] = field(default_factory=list)
    tool_repeats: list[RunEvalToolRepeat] = field(default_factory=list)
    errors: list[RunEvalErrorFact] = field(default_factory=list)
    ping_pong: list[str] = field(default_factory=list)
    event_types: dict[str, int] = field(default_factory=dict)
    digest: list[RunEvalDigestEvent] = field(default_factory=list)
    editable_catalog: RunEvalCatalog = field(default_factory=RunEvalCatalog)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['runId'] = self.run_id
        out['workflowId'] = self.workflow_id
        if self.workflow_name != "": out['workflowName'] = self.workflow_name
        out['status'] = self.status
        if self.input != "": out['input'] = self.input
        if self.project_id != "": out['projectId'] = self.project_id
        out['wallDurationMs'] = self.wall_duration_ms
        out['execDurationMs'] = self.exec_duration_ms
        out['usage'] = _wire_struct(self.usage)
        out['toolCalls'] = self.tool_calls
        out['artifactCount'] = self.artifact_count
        out['eventCount'] = self.event_count
        out['telemetryCount'] = self.telemetry_count
        out['nodes'] = _wire_struct_list(self.nodes)
        if self.tool_repeats: out['toolRepeats'] = _wire_struct_list(self.tool_repeats)
        if self.errors: out['errors'] = _wire_struct_list(self.errors)
        if self.ping_pong: out['pingPong'] = list(self.ping_pong)
        if self.event_types: out['eventTypes'] = (dict(self.event_types) if self.event_types is not None else None)
        out['digest'] = _wire_struct_list(self.digest)
        out['editableCatalog'] = _wire_struct(self.editable_catalog)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalFacts:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalFacts")
        obj = cls(
            run_id=_dec_string(_get(data, 'runId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            workflow_name=_dec_string(_get(data, 'workflowName')),
            status=_dec_string(_get(data, 'status')),
            input=_dec_string(_get(data, 'input')),
            project_id=_dec_string(_get(data, 'projectId')),
            wall_duration_ms=_dec_int(_get(data, 'wallDurationMs')),
            exec_duration_ms=_dec_int(_get(data, 'execDurationMs')),
            usage=_dec_struct(TokenUsage, _get(data, 'usage')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            artifact_count=_dec_int(_get(data, 'artifactCount')),
            event_count=_dec_int(_get(data, 'eventCount')),
            telemetry_count=_dec_int(_get(data, 'telemetryCount')),
            nodes=[_dec_struct(RunEvalNodeFact, x) for x in _dec_list(_get(data, 'nodes'))],
            tool_repeats=[_dec_struct(RunEvalToolRepeat, x) for x in _dec_list(_get(data, 'toolRepeats'))],
            errors=[_dec_struct(RunEvalErrorFact, x) for x in _dec_list(_get(data, 'errors'))],
            ping_pong=_dec_str_list(_get(data, 'pingPong')),
            event_types=_dec_int_map(_get(data, 'eventTypes')),
            digest=[_dec_struct(RunEvalDigestEvent, x) for x in _dec_list(_get(data, 'digest'))],
            editable_catalog=_dec_struct(RunEvalCatalog, _get(data, 'editableCatalog')),
        )
        return obj


@dataclass
class RunEvalFinding:
    severity: str = ""
    dimension: str = ""
    node_id: str = ""
    rule_id: str = ""
    message: str = ""
    evidence: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['severity'] = self.severity
        out['dimension'] = self.dimension
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.rule_id != "": out['ruleId'] = self.rule_id
        out['message'] = self.message
        if self.evidence != "": out['evidence'] = self.evidence
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalFinding:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalFinding")
        obj = cls(
            severity=_dec_string(_get(data, 'severity')),
            dimension=_dec_string(_get(data, 'dimension')),
            node_id=_dec_string(_get(data, 'nodeId')),
            rule_id=_dec_string(_get(data, 'ruleId')),
            message=_dec_string(_get(data, 'message')),
            evidence=_dec_string(_get(data, 'evidence')),
        )
        return obj


@dataclass
class RunEvalNodeFact:
    node_id: str = ""
    name: str = ""
    type: str = ""
    status: str = ""
    attempt: int = 0
    rework_count: int = 0
    max_attempts: int = 0
    max_reworks: int = 0
    tool_calls: int = 0
    duration_ms: int = 0
    usage: TokenUsage = field(default_factory=TokenUsage)
    error: str = ""
    lifecycle: int = 0
    artifacts: int = 0
    verification: int = 0
    agent_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['nodeId'] = self.node_id
        if self.name != "": out['name'] = self.name
        if self.type != "": out['type'] = self.type
        out['status'] = self.status
        out['attempt'] = self.attempt
        out['reworkCount'] = self.rework_count
        if self.max_attempts != 0: out['maxAttempts'] = self.max_attempts
        if self.max_reworks != 0: out['maxReworks'] = self.max_reworks
        out['toolCalls'] = self.tool_calls
        out['durationMs'] = self.duration_ms
        out['usage'] = _wire_struct(self.usage)
        if self.error != "": out['error'] = self.error
        out['lifecycleStarts'] = self.lifecycle
        out['artifacts'] = self.artifacts
        out['verificationEvents'] = self.verification
        if self.agent_id != "": out['agentId'] = self.agent_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalNodeFact:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalNodeFact")
        obj = cls(
            node_id=_dec_string(_get(data, 'nodeId')),
            name=_dec_string(_get(data, 'name')),
            type=_dec_string(_get(data, 'type')),
            status=_dec_string(_get(data, 'status')),
            attempt=_dec_int(_get(data, 'attempt')),
            rework_count=_dec_int(_get(data, 'reworkCount')),
            max_attempts=_dec_int(_get(data, 'maxAttempts')),
            max_reworks=_dec_int(_get(data, 'maxReworks')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            usage=_dec_struct(TokenUsage, _get(data, 'usage')),
            error=_dec_string(_get(data, 'error')),
            lifecycle=_dec_int(_get(data, 'lifecycleStarts')),
            artifacts=_dec_int(_get(data, 'artifacts')),
            verification=_dec_int(_get(data, 'verificationEvents')),
            agent_id=_dec_string(_get(data, 'agentId')),
        )
        return obj


@dataclass
class RunEvalRecommendation:
    id: str = ""
    title: str = ""
    rationale: str = ""
    target: str = ""
    target_id: str = ""
    action: str = ""
    node_id: str = ""
    set: dict[str, Any] = field(default_factory=dict)
    gate: VerificationGate | None = None
    text: str = ""
    status: str = ""
    applied_at: dt.datetime | None = None
    applied_target_id: str = ""
    apply_error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['title'] = self.title
        if self.rationale != "": out['rationale'] = self.rationale
        if self.target != "": out['target'] = self.target
        if self.target_id != "": out['targetId'] = self.target_id
        if self.action != "": out['action'] = self.action
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.set: out['set'] = (dict(self.set) if self.set is not None else None)
        if self.gate is not None: out['gate'] = (self.gate.to_wire() if self.gate is not None else None)
        if self.text != "": out['text'] = self.text
        if self.status != "": out['status'] = self.status
        if self.applied_at is not None: out['appliedAt'] = _wire_time_opt(self.applied_at)
        if self.applied_target_id != "": out['appliedTargetId'] = self.applied_target_id
        if self.apply_error != "": out['applyError'] = self.apply_error
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalRecommendation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalRecommendation")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            title=_dec_string(_get(data, 'title')),
            rationale=_dec_string(_get(data, 'rationale')),
            target=_dec_string(_get(data, 'target')),
            target_id=_dec_string(_get(data, 'targetId')),
            action=_dec_string(_get(data, 'action')),
            node_id=_dec_string(_get(data, 'nodeId')),
            set=_dec_any_map(_get(data, 'set')),
            gate=_dec_opt_struct(VerificationGate, _get(data, 'gate')),
            text=_dec_string(_get(data, 'text')),
            status=_dec_string(_get(data, 'status')),
            applied_at=_parse_time(_get(data, 'appliedAt')),
            applied_target_id=_dec_string(_get(data, 'appliedTargetId')),
            apply_error=_dec_string(_get(data, 'applyError')),
        )
        return obj


@dataclass
class RunEvalResult:
    score: int = 0
    passed: bool = False
    dimensions: dict[str, int] = field(default_factory=dict)
    findings: list[RunEvalFinding] = field(default_factory=list)
    summary: str = ""
    recommendations: list[RunEvalRecommendation] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['score'] = self.score
        out['passed'] = self.passed
        if self.dimensions: out['dimensions'] = (dict(self.dimensions) if self.dimensions is not None else None)
        if self.findings: out['findings'] = _wire_struct_list(self.findings)
        if self.summary != "": out['summary'] = self.summary
        if self.recommendations: out['recommendations'] = _wire_struct_list(self.recommendations)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalResult:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalResult")
        obj = cls(
            score=_dec_int(_get(data, 'score')),
            passed=_dec_bool(_get(data, 'passed')),
            dimensions=_dec_int_map(_get(data, 'dimensions')),
            findings=[_dec_struct(RunEvalFinding, x) for x in _dec_list(_get(data, 'findings'))],
            summary=_dec_string(_get(data, 'summary')),
            recommendations=[_dec_struct(RunEvalRecommendation, x) for x in _dec_list(_get(data, 'recommendations'))],
        )
        return obj


@dataclass
class RunEvalRecord:
    sop_detection: bool = False
    id: str = ""
    run_id: str = ""
    status: str = ""
    score: int = 0
    passed: bool = False
    model: str = ""
    policy: RunEvalPolicy = field(default_factory=RunEvalPolicy)
    facts: RunEvalFacts = field(default_factory=RunEvalFacts)
    result: RunEvalResult = field(default_factory=RunEvalResult)
    error: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.sop_detection: out['sopDetection'] = self.sop_detection
        out['id'] = self.id
        out['runId'] = self.run_id
        out['status'] = self.status
        out['score'] = self.score
        out['passed'] = self.passed
        if self.model != "": out['model'] = self.model
        out['policy'] = _wire_struct(self.policy)
        out['facts'] = _wire_struct(self.facts)
        out['result'] = _wire_struct(self.result)
        if self.error != "": out['error'] = self.error
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        out['finishedAt'] = _wire_time(self.finished_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalRecord:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalRecord")
        obj = cls(
            sop_detection=_dec_bool(_get(data, 'sopDetection')),
            id=_dec_string(_get(data, 'id')),
            run_id=_dec_string(_get(data, 'runId')),
            status=_dec_string(_get(data, 'status')),
            score=_dec_int(_get(data, 'score')),
            passed=_dec_bool(_get(data, 'passed')),
            model=_dec_string(_get(data, 'model')),
            policy=_dec_struct(RunEvalPolicy, _get(data, 'policy')),
            facts=_dec_struct(RunEvalFacts, _get(data, 'facts')),
            result=_dec_struct(RunEvalResult, _get(data, 'result')),
            error=_dec_string(_get(data, 'error')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
        )
        return obj


@dataclass
class RunEvalToolRepeat:
    node_id: str = ""
    tool: str = ""
    count: int = 0
    failed: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.node_id != "": out['nodeId'] = self.node_id
        out['tool'] = self.tool
        out['count'] = self.count
        out['failed'] = self.failed
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvalToolRepeat:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvalToolRepeat")
        obj = cls(
            node_id=_dec_string(_get(data, 'nodeId')),
            tool=_dec_string(_get(data, 'tool')),
            count=_dec_int(_get(data, 'count')),
            failed=_dec_int(_get(data, 'failed')),
        )
        return obj


@dataclass
class RunEvent:
    id: str = ""
    run_id: str = ""
    node_id: str = ""
    type: str = ""
    message: str = ""
    timestamp: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        out['type'] = self.type
        out['message'] = self.message
        out['timestamp'] = _wire_time(self.timestamp)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunEvent")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            type=_dec_string(_get(data, 'type')),
            message=_dec_string(_get(data, 'message')),
            timestamp=_parse_time(_get(data, 'timestamp')),
        )
        return obj


@dataclass
class RunExecutionInterval:
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['StartedAt'] = _wire_time(self.started_at)
        out['FinishedAt'] = _wire_time(self.finished_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunExecutionInterval:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunExecutionInterval")
        obj = cls(
            started_at=_parse_time(_get(data, 'StartedAt')),
            finished_at=_parse_time(_get(data, 'FinishedAt')),
        )
        return obj


@dataclass
class RunPreview:
    id: str = ""
    run_id: str = ""
    project_id: str = ""
    kind: str = ""
    status: str = ""
    source_path: str = ""
    storage_key: str = ""
    content_sha256: str = ""
    compressed_size: int = 0
    expanded_size: int = 0
    file_count: int = 0
    entry_file: str = ""
    spa_fallback: bool = False
    backend_url: str = ""
    owner_runner_id: str = ""
    screenshot_key: str = ""
    error_text: str = ""
    upload_token_hash: str = ""
    upload_max_bytes: int = 0
    upload_expires_at: dt.datetime | None = None
    archive_lease_until: dt.datetime | None = None
    last_accessed_at: dt.datetime | None = None
    expires_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    site_backends: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['runId'] = self.run_id
        if self.project_id != "": out['projectId'] = self.project_id
        out['kind'] = self.kind
        out['status'] = self.status
        if self.source_path != "": out['sourcePath'] = self.source_path
        if self.storage_key != "": out['storageKey'] = self.storage_key
        if self.content_sha256 != "": out['contentSha256'] = self.content_sha256
        if self.compressed_size != 0: out['compressedSize'] = self.compressed_size
        if self.expanded_size != 0: out['expandedSize'] = self.expanded_size
        if self.file_count != 0: out['fileCount'] = self.file_count
        if self.entry_file != "": out['entryFile'] = self.entry_file
        if self.spa_fallback: out['spaFallback'] = self.spa_fallback
        if self.backend_url != "": out['backendUrl'] = self.backend_url
        if self.owner_runner_id != "": out['ownerRunnerId'] = self.owner_runner_id
        if self.screenshot_key != "": out['screenshotKey'] = self.screenshot_key
        if self.error_text != "": out['errorText'] = self.error_text
        out['lastAccessedAt'] = _wire_time(self.last_accessed_at)
        out['expiresAt'] = _wire_time(self.expires_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.site_backends: out['siteBackends'] = (dict(self.site_backends) if self.site_backends is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunPreview:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunPreview")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            run_id=_dec_string(_get(data, 'runId')),
            project_id=_dec_string(_get(data, 'projectId')),
            kind=_dec_string(_get(data, 'kind')),
            status=_dec_string(_get(data, 'status')),
            source_path=_dec_string(_get(data, 'sourcePath')),
            storage_key=_dec_string(_get(data, 'storageKey')),
            content_sha256=_dec_string(_get(data, 'contentSha256')),
            compressed_size=_dec_int(_get(data, 'compressedSize')),
            expanded_size=_dec_int(_get(data, 'expandedSize')),
            file_count=_dec_int(_get(data, 'fileCount')),
            entry_file=_dec_string(_get(data, 'entryFile')),
            spa_fallback=_dec_bool(_get(data, 'spaFallback')),
            backend_url=_dec_string(_get(data, 'backendUrl')),
            owner_runner_id=_dec_string(_get(data, 'ownerRunnerId')),
            screenshot_key=_dec_string(_get(data, 'screenshotKey')),
            error_text=_dec_string(_get(data, 'errorText')),
            last_accessed_at=_parse_time(_get(data, 'lastAccessedAt')),
            expires_at=_parse_time(_get(data, 'expiresAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            site_backends=_dec_str_map(_get(data, 'siteBackends')),
        )
        return obj


@dataclass
class RunSummary:
    id: str = ""
    status: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    duration_ms: int = 0
    rework_count: int = 0
    total_tokens: int = 0
    tool_calls: int = 0
    artifacts: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['status'] = self.status
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        out['durationMs'] = self.duration_ms
        out['reworkCount'] = self.rework_count
        out['totalTokens'] = self.total_tokens
        out['toolCalls'] = self.tool_calls
        out['artifacts'] = self.artifacts
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunSummary:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunSummary")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            status=_dec_string(_get(data, 'status')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            rework_count=_dec_int(_get(data, 'reworkCount')),
            total_tokens=_dec_int(_get(data, 'totalTokens')),
            tool_calls=_dec_int(_get(data, 'toolCalls')),
            artifacts=_dec_int(_get(data, 'artifacts')),
        )
        return obj


@dataclass
class RunTiming:
    execution_ms: int = 0
    wall_ms: int = 0
    waiting_ms: int = 0
    executing: bool = False
    as_of: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['executionMs'] = self.execution_ms
        out['wallMs'] = self.wall_ms
        out['waitingMs'] = self.waiting_ms
        if self.executing: out['executing'] = self.executing
        out['asOf'] = _wire_time(self.as_of)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunTiming:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunTiming")
        obj = cls(
            execution_ms=_dec_int(_get(data, 'executionMs')),
            wall_ms=_dec_int(_get(data, 'wallMs')),
            waiting_ms=_dec_int(_get(data, 'waitingMs')),
            executing=_dec_bool(_get(data, 'executing')),
            as_of=_parse_time(_get(data, 'asOf')),
        )
        return obj


@dataclass
class Runner:
    id: str = ""
    name: str = ""
    os: str = ""
    arch: str = ""
    runner_version: str = ""
    labels: list[str] = field(default_factory=list)
    max_concurrency: int = 0
    native_sandbox_available: bool = False
    run_limit: int = 0
    status: str = ""
    runtimes: list[RunnerRuntime] = field(default_factory=list)
    last_seen_at: dt.datetime | None = None
    owner_user_id: int = 0
    shared_project_ids: list[str] = field(default_factory=list)
    login_models: dict[str, list[CLIModel]] = field(default_factory=dict)
    session_token_hash: str = ""
    session_expires_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    allow_privileged_sandbox: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['os'] = self.os
        out['arch'] = self.arch
        out['runnerVersion'] = self.runner_version
        if self.labels: out['labels'] = list(self.labels)
        out['maxConcurrency'] = self.max_concurrency
        out['nativeSandboxAvailable'] = self.native_sandbox_available
        out['runLimit'] = self.run_limit
        out['status'] = self.status
        if self.runtimes: out['runtimes'] = _wire_struct_list(self.runtimes)
        if self.last_seen_at is not None: out['lastSeenAt'] = _wire_time_opt(self.last_seen_at)
        if self.owner_user_id != 0: out['ownerUserId'] = self.owner_user_id
        if self.shared_project_ids: out['sharedProjectIds'] = list(self.shared_project_ids)
        if self.login_models: out['loginModels'] = ({k: _wire_struct_list(vs) for k, vs in self.login_models.items()} if self.login_models is not None else None)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        out['allowPrivilegedSandbox'] = self.allow_privileged_sandbox
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Runner:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Runner")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            os=_dec_string(_get(data, 'os')),
            arch=_dec_string(_get(data, 'arch')),
            runner_version=_dec_string(_get(data, 'runnerVersion')),
            labels=_dec_str_list(_get(data, 'labels')),
            max_concurrency=_dec_int(_get(data, 'maxConcurrency')),
            native_sandbox_available=_dec_bool(_get(data, 'nativeSandboxAvailable')),
            run_limit=_dec_int(_get(data, 'runLimit')),
            status=_dec_string(_get(data, 'status')),
            runtimes=[_dec_struct(RunnerRuntime, x) for x in _dec_list(_get(data, 'runtimes'))],
            last_seen_at=_parse_time(_get(data, 'lastSeenAt')),
            owner_user_id=_dec_int(_get(data, 'ownerUserId')),
            shared_project_ids=_dec_str_list(_get(data, 'sharedProjectIds')),
            login_models=_dec_struct_list_map(CLIModel, _get(data, 'loginModels')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            allow_privileged_sandbox=_dec_bool(_get(data, 'allowPrivilegedSandbox')),
        )
        return obj


@dataclass
class RunnerAlignResult:
    head: str = ""
    conflicts: list[str] = field(default_factory=list)
    blocks: list[ConflictBlock] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.head != "": out['head'] = self.head
        if self.conflicts: out['conflicts'] = list(self.conflicts)
        if self.blocks: out['blocks'] = _wire_struct_list(self.blocks)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerAlignResult:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerAlignResult")
        obj = cls(
            head=_dec_string(_get(data, 'head')),
            conflicts=_dec_str_list(_get(data, 'conflicts')),
            blocks=[_dec_struct(ConflictBlock, x) for x in _dec_list(_get(data, 'blocks'))],
        )
        return obj


@dataclass
class RunnerCLIStateRequirement:
    directory: str = ""
    files: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['directory'] = self.directory
        if self.files: out['files'] = list(self.files)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerCLIStateRequirement:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerCLIStateRequirement")
        obj = cls(
            directory=_dec_string(_get(data, 'directory')),
            files=_dec_str_list(_get(data, 'files')),
        )
        return obj


@dataclass
class RunnerHeartbeat:
    status: str = ""
    running_tasks: int = 0
    max_concurrency: int | None = None
    version: str = ""
    runtimes: list[RunnerRuntime] = field(default_factory=list)
    native_sandbox_available: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['status'] = self.status
        out['runningTasks'] = self.running_tasks
        if self.max_concurrency is not None: out['maxConcurrency'] = self.max_concurrency
        if self.version != "": out['version'] = self.version
        if self.runtimes: out['runtimes'] = _wire_struct_list(self.runtimes)
        out['nativeSandboxAvailable'] = self.native_sandbox_available
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerHeartbeat:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerHeartbeat")
        obj = cls(
            status=_dec_string(_get(data, 'status')),
            running_tasks=_dec_int(_get(data, 'runningTasks')),
            max_concurrency=_dec_opt_int(_get(data, 'maxConcurrency')),
            version=_dec_string(_get(data, 'version')),
            runtimes=[_dec_struct(RunnerRuntime, x) for x in _dec_list(_get(data, 'runtimes'))],
            native_sandbox_available=_dec_bool(_get(data, 'nativeSandboxAvailable')),
        )
        return obj


@dataclass
class RunnerInputFile:
    path: str = ""
    content: str = ""
    artifact_id: str = ""
    sha256: str = ""
    restore: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['path'] = self.path
        if self.content != "": out['content'] = self.content
        if self.artifact_id != "": out['artifactId'] = self.artifact_id
        if self.sha256 != "": out['sha256'] = self.sha256
        if self.restore: out['restore'] = self.restore
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerInputFile:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerInputFile")
        obj = cls(
            path=_dec_string(_get(data, 'path')),
            content=_dec_string(_get(data, 'content')),
            artifact_id=_dec_string(_get(data, 'artifactId')),
            sha256=_dec_string(_get(data, 'sha256')),
            restore=_dec_bool(_get(data, 'restore')),
        )
        return obj


@dataclass
class RunnerIntegrationResult:
    repository_id: str = ""
    name: str = ""
    work_branch: str = ""
    integrate_branch: str = ""
    head: str = ""
    conflicts: list[str] = field(default_factory=list)
    pushed_integrate: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.repository_id != "": out['repositoryId'] = self.repository_id
        if self.name != "": out['name'] = self.name
        out['workBranch'] = self.work_branch
        out['integrateBranch'] = self.integrate_branch
        if self.head != "": out['head'] = self.head
        if self.conflicts: out['conflicts'] = list(self.conflicts)
        if self.pushed_integrate: out['pushedIntegrate'] = self.pushed_integrate
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerIntegrationResult:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerIntegrationResult")
        obj = cls(
            repository_id=_dec_string(_get(data, 'repositoryId')),
            name=_dec_string(_get(data, 'name')),
            work_branch=_dec_string(_get(data, 'workBranch')),
            integrate_branch=_dec_string(_get(data, 'integrateBranch')),
            head=_dec_string(_get(data, 'head')),
            conflicts=_dec_str_list(_get(data, 'conflicts')),
            pushed_integrate=_dec_bool(_get(data, 'pushedIntegrate')),
        )
        return obj


@dataclass
class RunnerInvocation:
    archived_files: list[WorkspaceArtifactFile] = field(default_factory=list)
    run_id: str = ""
    node_id: str = ""
    invocation_id: str = ""
    language: str = ""
    resume_session_id: str = ""
    gate_result_path: str = ""
    disable_browser: bool = False
    executor: ExecutorDefinition = field(default_factory=ExecutorDefinition)
    agent: AgentDefinition = field(default_factory=AgentDefinition)
    assets: AgentAssetBundle = field(default_factory=AgentAssetBundle)
    artifacts: list[ArtifactContract] = field(default_factory=list)
    artifact_directory: str = ""
    repository_preview: RepositoryPreviewBuild | None = None
    inputs: list[RunnerInputFile] = field(default_factory=list)
    stale_inputs: list[str] = field(default_factory=list)
    report_outputs: bool = False
    artifact_transfer: bool = False
    output_files: list[str] = field(default_factory=list)
    fresh_output_files: list[str] = field(default_factory=list)
    recover_outputs: bool = False
    human_context: str = ""
    credential_source: str = ""
    code_buddy_api_key: str = ""
    code_buddy_base_url: str = ""
    code_buddy_internet_environment: str = ""
    codex_api_key: str = ""
    codex_base_url: str = ""
    codex_context_window: int = 0
    claude_code_api_key: str = ""
    claude_code_base_url: str = ""
    agent_cliapi_key: str = ""
    agent_cli_base_url: str = ""
    agent_cli_protocol: str = ""
    agent_cli_models: list[CLIModel] = field(default_factory=list)
    retained_output_sha256: dict[str, str] = field(default_factory=dict)
    mcp_call_servers: list[MCPServerDefinition] = field(default_factory=list)
    git_user_name: str = ""
    git_user_email: str = ""
    repository: RunnerRepository | None = None
    git_ssh_user_id: int = 0
    git_ssh_keys: dict[str, str] = field(default_factory=dict)
    git_http_user_id: int = 0
    git_http_credentials: dict[str, GitHTTPExecutionCredential] = field(default_factory=dict)
    repository_preparation_fallback: bool = False
    repositories: list[RunnerRepository] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.archived_files: out['archivedFiles'] = _wire_struct_list(self.archived_files)
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.invocation_id != "": out['invocationId'] = self.invocation_id
        if self.language != "": out['language'] = self.language
        if self.resume_session_id != "": out['resumeSessionId'] = self.resume_session_id
        if self.gate_result_path != "": out['gateResultPath'] = self.gate_result_path
        if self.disable_browser: out['disableBrowser'] = self.disable_browser
        out['executor'] = _wire_struct(self.executor)
        out['agent'] = _wire_struct(self.agent)
        out['assets'] = _wire_struct(self.assets)
        if self.artifacts: out['artifacts'] = _wire_struct_list(self.artifacts)
        if self.artifact_directory != "": out['artifactDirectory'] = self.artifact_directory
        if self.repository_preview is not None: out['repositoryPreview'] = (self.repository_preview.to_wire() if self.repository_preview is not None else None)
        if self.inputs: out['inputs'] = _wire_struct_list(self.inputs)
        if self.stale_inputs: out['staleInputs'] = list(self.stale_inputs)
        if self.report_outputs: out['reportOutputs'] = self.report_outputs
        if self.artifact_transfer: out['artifactTransfer'] = self.artifact_transfer
        if self.output_files: out['outputFiles'] = list(self.output_files)
        if self.fresh_output_files: out['freshOutputFiles'] = list(self.fresh_output_files)
        if self.recover_outputs: out['recoverOutputs'] = self.recover_outputs
        if self.human_context != "": out['humanContext'] = self.human_context
        if self.credential_source != "": out['credentialSource'] = self.credential_source
        if self.code_buddy_api_key != "": out['codebuddyApiKey'] = self.code_buddy_api_key
        if self.code_buddy_base_url != "": out['codebuddyBaseUrl'] = self.code_buddy_base_url
        if self.code_buddy_internet_environment != "": out['codebuddyInternetEnvironment'] = self.code_buddy_internet_environment
        if self.codex_api_key != "": out['codexApiKey'] = self.codex_api_key
        if self.codex_base_url != "": out['codexBaseUrl'] = self.codex_base_url
        if self.codex_context_window != 0: out['codexContextWindow'] = self.codex_context_window
        if self.claude_code_api_key != "": out['claudeCodeApiKey'] = self.claude_code_api_key
        if self.claude_code_base_url != "": out['claudeCodeBaseUrl'] = self.claude_code_base_url
        if self.agent_cliapi_key != "": out['agentCliApiKey'] = self.agent_cliapi_key
        if self.agent_cli_base_url != "": out['agentCliBaseUrl'] = self.agent_cli_base_url
        if self.agent_cli_protocol != "": out['agentCliProtocol'] = self.agent_cli_protocol
        if self.agent_cli_models: out['agentCliModels'] = _wire_struct_list(self.agent_cli_models)
        if self.retained_output_sha256: out['retainedOutputSha256'] = (dict(self.retained_output_sha256) if self.retained_output_sha256 is not None else None)
        if self.mcp_call_servers: out['mcpCallServers'] = _wire_struct_list(self.mcp_call_servers)
        if self.git_user_name != "": out['gitUserName'] = self.git_user_name
        if self.git_user_email != "": out['gitUserEmail'] = self.git_user_email
        if self.repository is not None: out['repository'] = (self.repository.to_wire() if self.repository is not None else None)
        if self.git_ssh_user_id != 0: out['gitSshUserId'] = self.git_ssh_user_id
        if self.git_ssh_keys: out['gitSshKeys'] = (dict(self.git_ssh_keys) if self.git_ssh_keys is not None else None)
        if self.git_http_user_id != 0: out['gitHttpUserId'] = self.git_http_user_id
        if self.git_http_credentials: out['gitHttpCredentials'] = ({k: _wire_struct(vs) for k, vs in self.git_http_credentials.items()} if self.git_http_credentials is not None else None)
        if self.repository_preparation_fallback: out['repositoryPreparationFallback'] = self.repository_preparation_fallback
        if self.repositories: out['repositories'] = _wire_struct_list(self.repositories)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerInvocation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerInvocation")
        obj = cls(
            archived_files=[_dec_struct(WorkspaceArtifactFile, x) for x in _dec_list(_get(data, 'archivedFiles'))],
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            invocation_id=_dec_string(_get(data, 'invocationId')),
            language=_dec_string(_get(data, 'language')),
            resume_session_id=_dec_string(_get(data, 'resumeSessionId')),
            gate_result_path=_dec_string(_get(data, 'gateResultPath')),
            disable_browser=_dec_bool(_get(data, 'disableBrowser')),
            executor=_dec_struct(ExecutorDefinition, _get(data, 'executor')),
            agent=_dec_struct(AgentDefinition, _get(data, 'agent')),
            assets=_dec_struct(AgentAssetBundle, _get(data, 'assets')),
            artifacts=[_dec_struct(ArtifactContract, x) for x in _dec_list(_get(data, 'artifacts'))],
            artifact_directory=_dec_string(_get(data, 'artifactDirectory')),
            repository_preview=_dec_opt_struct(RepositoryPreviewBuild, _get(data, 'repositoryPreview')),
            inputs=[_dec_struct(RunnerInputFile, x) for x in _dec_list(_get(data, 'inputs'))],
            stale_inputs=_dec_str_list(_get(data, 'staleInputs')),
            report_outputs=_dec_bool(_get(data, 'reportOutputs')),
            artifact_transfer=_dec_bool(_get(data, 'artifactTransfer')),
            output_files=_dec_str_list(_get(data, 'outputFiles')),
            fresh_output_files=_dec_str_list(_get(data, 'freshOutputFiles')),
            recover_outputs=_dec_bool(_get(data, 'recoverOutputs')),
            human_context=_dec_string(_get(data, 'humanContext')),
            credential_source=_dec_string(_get(data, 'credentialSource')),
            code_buddy_api_key=_dec_string(_get(data, 'codebuddyApiKey')),
            code_buddy_base_url=_dec_string(_get(data, 'codebuddyBaseUrl')),
            code_buddy_internet_environment=_dec_string(_get(data, 'codebuddyInternetEnvironment')),
            codex_api_key=_dec_string(_get(data, 'codexApiKey')),
            codex_base_url=_dec_string(_get(data, 'codexBaseUrl')),
            codex_context_window=_dec_int(_get(data, 'codexContextWindow')),
            claude_code_api_key=_dec_string(_get(data, 'claudeCodeApiKey')),
            claude_code_base_url=_dec_string(_get(data, 'claudeCodeBaseUrl')),
            agent_cliapi_key=_dec_string(_get(data, 'agentCliApiKey')),
            agent_cli_base_url=_dec_string(_get(data, 'agentCliBaseUrl')),
            agent_cli_protocol=_dec_string(_get(data, 'agentCliProtocol')),
            agent_cli_models=[_dec_struct(CLIModel, x) for x in _dec_list(_get(data, 'agentCliModels'))],
            retained_output_sha256=_dec_str_map(_get(data, 'retainedOutputSha256')),
            mcp_call_servers=[_dec_struct(MCPServerDefinition, x) for x in _dec_list(_get(data, 'mcpCallServers'))],
            git_user_name=_dec_string(_get(data, 'gitUserName')),
            git_user_email=_dec_string(_get(data, 'gitUserEmail')),
            repository=_dec_opt_struct(RunnerRepository, _get(data, 'repository')),
            git_ssh_user_id=_dec_int(_get(data, 'gitSshUserId')),
            git_ssh_keys=_dec_str_map(_get(data, 'gitSshKeys')),
            git_http_user_id=_dec_int(_get(data, 'gitHttpUserId')),
            git_http_credentials=_dec_struct_map(GitHTTPExecutionCredential, _get(data, 'gitHttpCredentials')),
            repository_preparation_fallback=_dec_bool(_get(data, 'repositoryPreparationFallback')),
            repositories=[_dec_struct(RunnerRepository, x) for x in _dec_list(_get(data, 'repositories'))],
        )
        return obj


@dataclass
class RunnerLoad:
    occupied_runs: int = 0
    running_runs: int = 0
    queued_runs: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['occupiedRuns'] = self.occupied_runs
        out['runningRuns'] = self.running_runs
        out['queuedRuns'] = self.queued_runs
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerLoad:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerLoad")
        obj = cls(
            occupied_runs=_dec_int(_get(data, 'occupiedRuns')),
            running_runs=_dec_int(_get(data, 'runningRuns')),
            queued_runs=_dec_int(_get(data, 'queuedRuns')),
        )
        return obj


@dataclass
class RunnerMaintenanceRequest:
    provider: str = ""
    apply: bool = False
    status_only: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.provider != "": out['provider'] = self.provider
        if self.apply: out['apply'] = self.apply
        if self.status_only: out['statusOnly'] = self.status_only
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerMaintenanceRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerMaintenanceRequest")
        obj = cls(
            provider=_dec_string(_get(data, 'provider')),
            apply=_dec_bool(_get(data, 'apply')),
            status_only=_dec_bool(_get(data, 'statusOnly')),
        )
        return obj


@dataclass
class RunnerMaintenanceResult:
    status: str = ""
    current: str = ""
    version: str = ""
    message: str = ""
    can_update: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['status'] = self.status
        if self.current != "": out['current'] = self.current
        if self.version != "": out['version'] = self.version
        if self.message != "": out['message'] = self.message
        if self.can_update: out['canUpdate'] = self.can_update
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerMaintenanceResult:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerMaintenanceResult")
        obj = cls(
            status=_dec_string(_get(data, 'status')),
            current=_dec_string(_get(data, 'current')),
            version=_dec_string(_get(data, 'version')),
            message=_dec_string(_get(data, 'message')),
            can_update=_dec_bool(_get(data, 'canUpdate')),
        )
        return obj


@dataclass
class RunnerPreviewArchiveSpec:
    preview_id: str = ""
    run_id: str = ""
    workspace_run_id: str = ""
    source_path: str = ""
    index_file: str = ""
    spa_fallback: bool = False
    max_files: int = 0
    max_bytes: int = 0
    upload_url: str = ""
    upload_token: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['previewId'] = self.preview_id
        out['runId'] = self.run_id
        if self.workspace_run_id != "": out['workspaceRunId'] = self.workspace_run_id
        out['sourcePath'] = self.source_path
        out['indexFile'] = self.index_file
        if self.spa_fallback: out['spaFallback'] = self.spa_fallback
        out['maxFiles'] = self.max_files
        out['maxBytes'] = self.max_bytes
        if self.upload_url != "": out['uploadUrl'] = self.upload_url
        if self.upload_token != "": out['uploadToken'] = self.upload_token
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerPreviewArchiveSpec:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerPreviewArchiveSpec")
        obj = cls(
            preview_id=_dec_string(_get(data, 'previewId')),
            run_id=_dec_string(_get(data, 'runId')),
            workspace_run_id=_dec_string(_get(data, 'workspaceRunId')),
            source_path=_dec_string(_get(data, 'sourcePath')),
            index_file=_dec_string(_get(data, 'indexFile')),
            spa_fallback=_dec_bool(_get(data, 'spaFallback')),
            max_files=_dec_int(_get(data, 'maxFiles')),
            max_bytes=_dec_int(_get(data, 'maxBytes')),
            upload_url=_dec_string(_get(data, 'uploadUrl')),
            upload_token=_dec_string(_get(data, 'uploadToken')),
        )
        return obj


@dataclass
class RunnerRepository:
    repository_id: str = ""
    name: str = ""
    clone_url: str = ""
    ref: str = ""
    work_branch: str = ""
    git_token: str = ""
    use_ssh: bool = False
    require_existing_work_branch: bool = False
    create_new_work_branch: bool = False
    shallow_clone: bool = False
    preserve_checkout: bool = False
    dir: str = ""
    sync_work_branch: bool = False
    integrate_branch: str = ""
    push_integrate: bool = False
    shared_push_target: str = ""
    default_branch: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.repository_id != "": out['repositoryId'] = self.repository_id
        if self.name != "": out['name'] = self.name
        if self.clone_url != "": out['cloneUrl'] = self.clone_url
        if self.ref != "": out['ref'] = self.ref
        if self.work_branch != "": out['workBranch'] = self.work_branch
        if self.git_token != "": out['gitToken'] = self.git_token
        if self.use_ssh: out['useSsh'] = self.use_ssh
        if self.require_existing_work_branch: out['requireExistingWorkBranch'] = self.require_existing_work_branch
        if self.create_new_work_branch: out['createNewWorkBranch'] = self.create_new_work_branch
        if self.shallow_clone: out['shallowClone'] = self.shallow_clone
        if self.preserve_checkout: out['preserveCheckout'] = self.preserve_checkout
        if self.dir != "": out['dir'] = self.dir
        if self.sync_work_branch: out['syncWorkBranch'] = self.sync_work_branch
        if self.integrate_branch != "": out['integrateBranch'] = self.integrate_branch
        if self.push_integrate: out['pushIntegrate'] = self.push_integrate
        if self.shared_push_target != "": out['sharedPushTarget'] = self.shared_push_target
        if self.default_branch != "": out['defaultBranch'] = self.default_branch
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerRepository:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerRepository")
        obj = cls(
            repository_id=_dec_string(_get(data, 'repositoryId')),
            name=_dec_string(_get(data, 'name')),
            clone_url=_dec_string(_get(data, 'cloneUrl')),
            ref=_dec_string(_get(data, 'ref')),
            work_branch=_dec_string(_get(data, 'workBranch')),
            git_token=_dec_string(_get(data, 'gitToken')),
            use_ssh=_dec_bool(_get(data, 'useSsh')),
            require_existing_work_branch=_dec_bool(_get(data, 'requireExistingWorkBranch')),
            create_new_work_branch=_dec_bool(_get(data, 'createNewWorkBranch')),
            shallow_clone=_dec_bool(_get(data, 'shallowClone')),
            preserve_checkout=_dec_bool(_get(data, 'preserveCheckout')),
            dir=_dec_string(_get(data, 'dir')),
            sync_work_branch=_dec_bool(_get(data, 'syncWorkBranch')),
            integrate_branch=_dec_string(_get(data, 'integrateBranch')),
            push_integrate=_dec_bool(_get(data, 'pushIntegrate')),
            shared_push_target=_dec_string(_get(data, 'sharedPushTarget')),
            default_branch=_dec_string(_get(data, 'defaultBranch')),
        )
        return obj


@dataclass
class RunnerRuntime:
    provider: str = ""
    binary_path: str = ""
    version: str = ""
    capabilities: list[str] = field(default_factory=list)
    status: str = ""
    auth_mode: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['provider'] = self.provider
        out['binaryPath'] = self.binary_path
        if self.version != "": out['version'] = self.version
        if self.capabilities: out['capabilities'] = list(self.capabilities)
        out['status'] = self.status
        if self.auth_mode != "": out['authMode'] = self.auth_mode
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerRuntime:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerRuntime")
        obj = cls(
            provider=_dec_string(_get(data, 'provider')),
            binary_path=_dec_string(_get(data, 'binaryPath')),
            version=_dec_string(_get(data, 'version')),
            capabilities=_dec_str_list(_get(data, 'capabilities')),
            status=_dec_string(_get(data, 'status')),
            auth_mode=_dec_string(_get(data, 'authMode')),
        )
        return obj


@dataclass
class RunnerSandboxRequirements:
    cli_states: list[RunnerCLIStateRequirement] = field(default_factory=list)
    private_home: bool = False
    bun_fs: bool = False
    runner_login_relay: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.cli_states: out['cliStates'] = _wire_struct_list(self.cli_states)
        if self.private_home: out['privateHome'] = self.private_home
        if self.bun_fs: out['bunFS'] = self.bun_fs
        if self.runner_login_relay: out['runnerLoginRelay'] = self.runner_login_relay
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerSandboxRequirements:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerSandboxRequirements")
        obj = cls(
            cli_states=[_dec_struct(RunnerCLIStateRequirement, x) for x in _dec_list(_get(data, 'cliStates'))],
            private_home=_dec_bool(_get(data, 'privateHome')),
            bun_fs=_dec_bool(_get(data, 'bunFS')),
            runner_login_relay=_dec_bool(_get(data, 'runnerLoginRelay')),
        )
        return obj


@dataclass
class SandboxProfile:
    id: str = ""
    name: str = ""
    description: str = ""
    toolchain: str = ""
    project_id: str = ""
    shared: bool = False
    driver: str = ""
    read_only_root_fs: bool = False
    dependency_cache: bool = False
    privileged: bool = False
    network_disabled: bool = False
    cpu_millicores: int = 0
    memory_mib: int = 0
    storage_mib: int = 0
    environment: dict[str, str] = field(default_factory=dict)
    dockerfile: SandboxDockerfile | None = None
    dockerfile_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.description != "": out['description'] = self.description
        if self.toolchain != "": out['toolchain'] = self.toolchain
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        out['driver'] = self.driver
        out['readOnlyRootFS'] = self.read_only_root_fs
        if self.dependency_cache: out['dependencyCache'] = self.dependency_cache
        if self.privileged: out['privileged'] = self.privileged
        if self.network_disabled: out['networkDisabled'] = self.network_disabled
        if self.cpu_millicores != 0: out['cpuMillicores'] = self.cpu_millicores
        if self.memory_mib != 0: out['memoryMiB'] = self.memory_mib
        if self.storage_mib != 0: out['storageMiB'] = self.storage_mib
        if self.environment: out['environment'] = (dict(self.environment) if self.environment is not None else None)
        if self.dockerfile is not None: out['dockerfile'] = (self.dockerfile.to_wire() if self.dockerfile is not None else None)
        if self.dockerfile_id != "": out['dockerfileId'] = self.dockerfile_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SandboxProfile:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SandboxProfile")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            description=_dec_string(_get(data, 'description')),
            toolchain=_dec_string(_get(data, 'toolchain')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            driver=_dec_string(_get(data, 'driver')),
            read_only_root_fs=_dec_bool(_get(data, 'readOnlyRootFS')),
            dependency_cache=_dec_bool(_get(data, 'dependencyCache')),
            privileged=_dec_bool(_get(data, 'privileged')),
            network_disabled=_dec_bool(_get(data, 'networkDisabled')),
            cpu_millicores=_dec_int(_get(data, 'cpuMillicores')),
            memory_mib=_dec_int(_get(data, 'memoryMiB')),
            storage_mib=_dec_int(_get(data, 'storageMiB')),
            environment=_dec_str_map(_get(data, 'environment')),
            dockerfile=_dec_opt_struct(SandboxDockerfile, _get(data, 'dockerfile')),
            dockerfile_id=_dec_string(_get(data, 'dockerfileId')),
        )
        return obj


@dataclass
class RunnerSandboxSpec:
    requirements: RunnerSandboxRequirements | None = None
    profile: SandboxProfile = field(default_factory=SandboxProfile)
    dockerfile: DockerfileDefinition | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.requirements is not None: out['requirements'] = (self.requirements.to_wire() if self.requirements is not None else None)
        out['profile'] = _wire_struct(self.profile)
        if self.dockerfile is not None: out['dockerfile'] = (self.dockerfile.to_wire() if self.dockerfile is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerSandboxSpec:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerSandboxSpec")
        obj = cls(
            requirements=_dec_opt_struct(RunnerSandboxRequirements, _get(data, 'requirements')),
            profile=_dec_struct(SandboxProfile, _get(data, 'profile')),
            dockerfile=_dec_opt_struct(DockerfileDefinition, _get(data, 'dockerfile')),
        )
        raw_env = _get(data, "environment") if isinstance(data, dict) else None
        env_id = ""
        env_vars: dict[str, str] = {}
        if raw_env is not None:
            if not isinstance(raw_env, dict):
                raise _JSONDecodeError("cannot unmarshal environment into Go value of type struct")
            env_id = _dec_string(_get(raw_env, "id")).strip()
            raw_vars = _get(raw_env, "variables")
            if raw_vars is not None:
                env_vars = _dec_str_map(raw_vars)
        driver = obj.profile.driver.strip()
        if driver not in ("docker", "native", "seatbelt", "bwrap") or driver == "docker" or not env_id:
            return obj
        for key, value in env_vars.items():
            if key == "PATH" or "$PREFIX" in value or "${PREFIX}" in value:
                continue
            if "$AGENTFLOW_ENVIRONMENT_ROOT" in value or "${AGENTFLOW_ENVIRONMENT_ROOT}" in value:
                continue
            if key in obj.profile.environment:
                continue
            obj.profile.environment[key] = value
        return obj


@dataclass
class RunnerTask:
    id: str = ""
    runner_id: str = ""
    provider: str = ""
    prompt: str = ""
    workspace: str = ""
    args: list[str] = field(default_factory=list)
    status: str = ""
    desired_state: str = ""
    lease_owner: str = ""
    lease_until: dt.datetime | None = None
    attempt: int = 0
    max_attempts: int = 0
    exit_code: int | None = None
    result: str = ""
    error: str = ""
    started_at: dt.datetime | None = None
    completed_at: dt.datetime | None = None
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None
    run_id: str = ""
    node_id: str = ""
    invocation: RunnerInvocation | None = None
    git_ssh_known_hosts: GitSSHKnownHosts | None = None
    project_credential_ids: list[str] = field(default_factory=list)
    project_credential_env: dict[str, str] = field(default_factory=dict)
    sandbox: RunnerSandboxSpec | None = None
    command: str = ""
    action: str = ""
    work_branch_message: str = ""
    integration_label: str = ""
    artifacts: dict[str, str] = field(default_factory=dict)
    outputs: RunnerTaskOutputs | None = None
    preview_archive: RunnerPreviewArchiveSpec | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.runner_id != "": out['runnerId'] = self.runner_id
        out['provider'] = self.provider
        out['prompt'] = self.prompt
        if self.workspace != "": out['workspace'] = self.workspace
        if self.args: out['args'] = list(self.args)
        out['status'] = self.status
        if self.desired_state != "": out['desiredState'] = self.desired_state
        if self.lease_owner != "": out['leaseOwner'] = self.lease_owner
        if self.lease_until is not None: out['leaseUntil'] = _wire_time_opt(self.lease_until)
        out['attempt'] = self.attempt
        out['maxAttempts'] = self.max_attempts
        if self.exit_code is not None: out['exitCode'] = self.exit_code
        if self.result != "": out['result'] = self.result
        if self.error != "": out['error'] = self.error
        if self.started_at is not None: out['startedAt'] = _wire_time_opt(self.started_at)
        if self.completed_at is not None: out['completedAt'] = _wire_time_opt(self.completed_at)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        if self.run_id != "": out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        if self.invocation is not None: out['invocation'] = (self.invocation.to_wire() if self.invocation is not None else None)
        if self.git_ssh_known_hosts is not None: out['gitSshKnownHosts'] = (self.git_ssh_known_hosts.to_wire() if self.git_ssh_known_hosts is not None else None)
        if self.project_credential_ids: out['projectCredentialIds'] = list(self.project_credential_ids)
        if self.project_credential_env: out['projectCredentialEnv'] = (dict(self.project_credential_env) if self.project_credential_env is not None else None)
        if self.sandbox is not None: out['sandbox'] = (self.sandbox.to_wire() if self.sandbox is not None else None)
        if self.command != "": out['command'] = self.command
        if self.action != "": out['action'] = self.action
        if self.work_branch_message != "": out['workBranchMessage'] = self.work_branch_message
        if self.integration_label != "": out['integrationLabel'] = self.integration_label
        if self.artifacts: out['artifacts'] = (dict(self.artifacts) if self.artifacts is not None else None)
        if self.outputs is not None: out['outputs'] = (self.outputs.to_wire() if self.outputs is not None else None)
        if self.preview_archive is not None: out['previewArchive'] = (self.preview_archive.to_wire() if self.preview_archive is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerTask:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerTask")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            runner_id=_dec_string(_get(data, 'runnerId')),
            provider=_dec_string(_get(data, 'provider')),
            prompt=_dec_string(_get(data, 'prompt')),
            workspace=_dec_string(_get(data, 'workspace')),
            args=_dec_str_list(_get(data, 'args')),
            status=_dec_string(_get(data, 'status')),
            desired_state=_dec_string(_get(data, 'desiredState')),
            lease_owner=_dec_string(_get(data, 'leaseOwner')),
            lease_until=_parse_time(_get(data, 'leaseUntil')),
            attempt=_dec_int(_get(data, 'attempt')),
            max_attempts=_dec_int(_get(data, 'maxAttempts')),
            exit_code=_dec_opt_int(_get(data, 'exitCode')),
            result=_dec_string(_get(data, 'result')),
            error=_dec_string(_get(data, 'error')),
            started_at=_parse_time(_get(data, 'startedAt')),
            completed_at=_parse_time(_get(data, 'completedAt')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            invocation=_dec_opt_struct(RunnerInvocation, _get(data, 'invocation')),
            git_ssh_known_hosts=_dec_opt_struct(GitSSHKnownHosts, _get(data, 'gitSshKnownHosts')),
            project_credential_ids=_dec_str_list(_get(data, 'projectCredentialIds')),
            project_credential_env=_dec_str_map(_get(data, 'projectCredentialEnv')),
            sandbox=_dec_opt_struct(RunnerSandboxSpec, _get(data, 'sandbox')),
            command=_dec_string(_get(data, 'command')),
            action=_dec_string(_get(data, 'action')),
            work_branch_message=_dec_string(_get(data, 'workBranchMessage')),
            integration_label=_dec_string(_get(data, 'integrationLabel')),
            artifacts=_dec_str_map(_get(data, 'artifacts')),
            outputs=_dec_opt_struct(RunnerTaskOutputs, _get(data, 'outputs')),
            preview_archive=_dec_opt_struct(RunnerPreviewArchiveSpec, _get(data, 'previewArchive')),
        )
        return obj


@dataclass
class RunnerTaskEvent:
    seq: int = 0
    type: str = ""
    data: str = ""
    ts: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['seq'] = self.seq
        out['type'] = self.type
        out['data'] = self.data
        out['ts'] = _wire_time(self.ts)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerTaskEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerTaskEvent")
        obj = cls(
            seq=_dec_int(_get(data, 'seq')),
            type=_dec_string(_get(data, 'type')),
            data=_dec_string(_get(data, 'data')),
            ts=_parse_time(_get(data, 'ts')),
        )
        return obj


@dataclass
class RunnerTaskOutputs:
    recovery_state: str = ""
    files: dict[str, str] = field(default_factory=dict)
    too_large: list[str] = field(default_factory=list)
    file_blobs: dict[str, ArtifactBlob] = field(default_factory=dict)
    file_errors: dict[str, str] = field(default_factory=dict)
    fresh_output_files: list[str] = field(default_factory=list)
    patches: dict[str, str] = field(default_factory=dict)
    recovered: list[str] = field(default_factory=list)
    facts: RunnerWorkspaceFacts | None = None
    repository_preview: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.recovery_state != "": out['recoveryState'] = self.recovery_state
        if self.files: out['files'] = (dict(self.files) if self.files is not None else None)
        if self.too_large: out['tooLarge'] = list(self.too_large)
        if self.file_blobs: out['fileBlobs'] = ({k: _wire_struct(vs) for k, vs in self.file_blobs.items()} if self.file_blobs is not None else None)
        if self.file_errors: out['fileErrors'] = (dict(self.file_errors) if self.file_errors is not None else None)
        if self.fresh_output_files: out['freshOutputFiles'] = list(self.fresh_output_files)
        if self.patches: out['patches'] = (dict(self.patches) if self.patches is not None else None)
        if self.recovered: out['recovered'] = list(self.recovered)
        if self.facts is not None: out['facts'] = (self.facts.to_wire() if self.facts is not None else None)
        if self.repository_preview != "": out['repositoryPreview'] = self.repository_preview
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerTaskOutputs:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerTaskOutputs")
        obj = cls(
            recovery_state=_dec_string(_get(data, 'recoveryState')),
            files=_dec_str_map(_get(data, 'files')),
            too_large=_dec_str_list(_get(data, 'tooLarge')),
            file_blobs=_dec_struct_map(ArtifactBlob, _get(data, 'fileBlobs')),
            file_errors=_dec_str_map(_get(data, 'fileErrors')),
            fresh_output_files=_dec_str_list(_get(data, 'freshOutputFiles')),
            patches=_dec_str_map(_get(data, 'patches')),
            recovered=_dec_str_list(_get(data, 'recovered')),
            facts=_dec_opt_struct(RunnerWorkspaceFacts, _get(data, 'facts')),
            repository_preview=_dec_string(_get(data, 'repositoryPreview')),
        )
        return obj


@dataclass
class RunnerToolRequest:
    supports_cancel: bool = False
    token: str = ""
    body: Any = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.supports_cancel: out['supportsCancel'] = self.supports_cancel
        out['token'] = self.token
        out['body'] = _wire_raw(self.body)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerToolRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerToolRequest")
        obj = cls(
            supports_cancel=_dec_bool(_get(data, 'supportsCancel')),
            token=_dec_string(_get(data, 'token')),
            body=_copy_raw(_get(data, 'body')),
        )
        return obj


@dataclass
class RunnerToolResponse:
    body: Any = None
    error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if _has_raw(self.body): out['body'] = _wire_raw(self.body)
        if self.error != "": out['error'] = self.error
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerToolResponse:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerToolResponse")
        obj = cls(
            body=_copy_raw(_get(data, 'body')),
            error=_dec_string(_get(data, 'error')),
        )
        return obj


@dataclass
class RunnerWorkBranchHead:
    repository_id: str = ""
    name: str = ""
    work_branch: str = ""
    head: str = ""
    shared_branch: str = ""
    shared_head: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.repository_id != "": out['repositoryId'] = self.repository_id
        if self.name != "": out['name'] = self.name
        out['workBranch'] = self.work_branch
        out['head'] = self.head
        if self.shared_branch != "": out['sharedBranch'] = self.shared_branch
        if self.shared_head != "": out['sharedHead'] = self.shared_head
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerWorkBranchHead:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerWorkBranchHead")
        obj = cls(
            repository_id=_dec_string(_get(data, 'repositoryId')),
            name=_dec_string(_get(data, 'name')),
            work_branch=_dec_string(_get(data, 'workBranch')),
            head=_dec_string(_get(data, 'head')),
            shared_branch=_dec_string(_get(data, 'sharedBranch')),
            shared_head=_dec_string(_get(data, 'sharedHead')),
        )
        return obj


@dataclass
class RunnerWorkspaceFacts:
    frontend: bool = False
    frontend_evidence: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['frontend'] = self.frontend
        if self.frontend_evidence != "": out['frontendEvidence'] = self.frontend_evidence
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerWorkspaceFacts:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerWorkspaceFacts")
        obj = cls(
            frontend=_dec_bool(_get(data, 'frontend')),
            frontend_evidence=_dec_string(_get(data, 'frontendEvidence')),
        )
        return obj


@dataclass
class RunnerWorkspaceRequest:
    workspace_root_settings: RunnerWorkspaceRootSettings | None = None
    workspace_root_owner_id: int = 0
    maintenance: RunnerMaintenanceRequest | None = None
    model_provider: str = ""
    ssh_host_key_address: str = ""
    ssh_host_key_owner_id: int = 0
    conversation: Any = None
    run_kind: str = ""
    concurrent_edit: bool = False
    checkpoint_transfer: WorkspaceCheckpointTransfer | None = None
    refresh_clean_repositories: bool = False
    preparation_node_id: str = ""
    preparation_output: str = ""
    preparation_invocation: RunnerInvocation | None = None
    sandbox: RunnerSandboxSpec | None = None
    workflow: WorkflowDefinition | None = None
    artifact_files: list[WorkspaceArtifactFile] = field(default_factory=list)
    checkpoint_lease: str = ""
    checkpoint: bytes | None = None
    terminal: WorkspaceTerminalRequest | None = None
    terminal_owner: int = 0
    terminal_git_ssh_keys: dict[str, str] = field(default_factory=dict)
    git_ssh_known_hosts: GitSSHKnownHosts | None = None
    terminal_git_http_credentials: dict[str, GitHTTPExecutionCredential] = field(default_factory=dict)
    preview_service: WorkspacePreviewServiceRequest | None = None
    browser: BrowserRequest | None = None
    workspace_run_id: str = ""
    run_id: str = ""
    run_status: str = ""
    workspace_layout: str = ""
    operation: str = ""
    include_host_path: bool = False
    content: str = ""
    expected_sha256: str = ""
    path: str = ""
    query: str = ""
    ref: str = ""
    repositories: list[RepositoryContext] = field(default_factory=list)

    def reads_git(self) -> bool:
        from .runner_workspace import runner_workspace_request_reads_git

        return runner_workspace_request_reads_git(self)

    def is_browser_preview(self) -> bool:
        from .runner_workspace import runner_workspace_request_is_browser_preview

        return runner_workspace_request_is_browser_preview(self)

    def is_file_operation(self) -> bool:
        from .runner_workspace import runner_workspace_request_is_file_operation

        return runner_workspace_request_is_file_operation(self)

    def cancel_with_caller(self) -> bool:
        from .runner_workspace import runner_workspace_request_cancel_with_caller

        return runner_workspace_request_cancel_with_caller(self)

    ReadsGit = reads_git
    IsBrowserPreview = is_browser_preview
    IsFileOperation = is_file_operation
    CancelWithCaller = cancel_with_caller

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.workspace_root_settings is not None: out['workspaceRootSettings'] = (self.workspace_root_settings.to_wire() if self.workspace_root_settings is not None else None)
        if self.workspace_root_owner_id != 0: out['workspaceRootOwnerId'] = self.workspace_root_owner_id
        if self.maintenance is not None: out['maintenance'] = (self.maintenance.to_wire() if self.maintenance is not None else None)
        if self.model_provider != "": out['modelProvider'] = self.model_provider
        if self.ssh_host_key_address != "": out['sshHostKeyAddress'] = self.ssh_host_key_address
        if self.ssh_host_key_owner_id != 0: out['sshHostKeyOwnerId'] = self.ssh_host_key_owner_id
        if _has_raw(self.conversation): out['conversation'] = _wire_raw(self.conversation)
        if self.run_kind != "": out['runKind'] = self.run_kind
        if self.concurrent_edit: out['concurrentEdit'] = self.concurrent_edit
        if self.checkpoint_transfer is not None: out['checkpointTransfer'] = (self.checkpoint_transfer.to_wire() if self.checkpoint_transfer is not None else None)
        if self.refresh_clean_repositories: out['refreshCleanRepositories'] = self.refresh_clean_repositories
        if self.preparation_node_id != "": out['preparationNodeId'] = self.preparation_node_id
        if self.preparation_output != "": out['preparationOutput'] = self.preparation_output
        if self.preparation_invocation is not None: out['preparationInvocation'] = (self.preparation_invocation.to_wire() if self.preparation_invocation is not None else None)
        if self.sandbox is not None: out['sandbox'] = (self.sandbox.to_wire() if self.sandbox is not None else None)
        if self.workflow is not None: out['workflow'] = (self.workflow.to_wire() if self.workflow is not None else None)
        if self.artifact_files: out['artifactFiles'] = _wire_struct_list(self.artifact_files)
        if self.checkpoint_lease != "": out['checkpointLease'] = self.checkpoint_lease
        if self.checkpoint: out['checkpoint'] = _wire_bytes(self.checkpoint)
        if self.terminal is not None: out['terminal'] = (self.terminal.to_wire() if self.terminal is not None else None)
        if self.terminal_owner != 0: out['terminalOwner'] = self.terminal_owner
        if self.terminal_git_ssh_keys: out['terminalGitSshKeys'] = (dict(self.terminal_git_ssh_keys) if self.terminal_git_ssh_keys is not None else None)
        if self.git_ssh_known_hosts is not None: out['gitSshKnownHosts'] = (self.git_ssh_known_hosts.to_wire() if self.git_ssh_known_hosts is not None else None)
        if self.terminal_git_http_credentials: out['terminalGitHttpCredentials'] = ({k: _wire_struct(vs) for k, vs in self.terminal_git_http_credentials.items()} if self.terminal_git_http_credentials is not None else None)
        if self.preview_service is not None: out['previewService'] = (self.preview_service.to_wire() if self.preview_service is not None else None)
        if self.browser is not None: out['browser'] = (self.browser.to_wire() if self.browser is not None else None)
        if self.workspace_run_id != "": out['workspaceRunId'] = self.workspace_run_id
        out['runId'] = self.run_id
        if self.run_status != "": out['runStatus'] = self.run_status
        if self.workspace_layout != "": out['workspaceLayout'] = self.workspace_layout
        out['operation'] = self.operation
        if self.include_host_path: out['includeHostPath'] = self.include_host_path
        if self.content != "": out['content'] = self.content
        if self.expected_sha256 != "": out['expectedSha256'] = self.expected_sha256
        if self.path != "": out['path'] = self.path
        if self.query != "": out['query'] = self.query
        if self.ref != "": out['ref'] = self.ref
        if self.repositories: out['repositories'] = _wire_struct_list(self.repositories)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerWorkspaceRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerWorkspaceRequest")
        obj = cls(
            workspace_root_settings=_dec_opt_struct(RunnerWorkspaceRootSettings, _get(data, 'workspaceRootSettings')),
            workspace_root_owner_id=_dec_int(_get(data, 'workspaceRootOwnerId')),
            maintenance=_dec_opt_struct(RunnerMaintenanceRequest, _get(data, 'maintenance')),
            model_provider=_dec_string(_get(data, 'modelProvider')),
            ssh_host_key_address=_dec_string(_get(data, 'sshHostKeyAddress')),
            ssh_host_key_owner_id=_dec_int(_get(data, 'sshHostKeyOwnerId')),
            conversation=_copy_raw(_get(data, 'conversation')),
            run_kind=_dec_string(_get(data, 'runKind')),
            concurrent_edit=_dec_bool(_get(data, 'concurrentEdit')),
            checkpoint_transfer=_dec_opt_struct(WorkspaceCheckpointTransfer, _get(data, 'checkpointTransfer')),
            refresh_clean_repositories=_dec_bool(_get(data, 'refreshCleanRepositories')),
            preparation_node_id=_dec_string(_get(data, 'preparationNodeId')),
            preparation_output=_dec_string(_get(data, 'preparationOutput')),
            preparation_invocation=_dec_opt_struct(RunnerInvocation, _get(data, 'preparationInvocation')),
            sandbox=_dec_opt_struct(RunnerSandboxSpec, _get(data, 'sandbox')),
            workflow=_dec_opt_struct(WorkflowDefinition, _get(data, 'workflow')),
            artifact_files=[_dec_struct(WorkspaceArtifactFile, x) for x in _dec_list(_get(data, 'artifactFiles'))],
            checkpoint_lease=_dec_string(_get(data, 'checkpointLease')),
            checkpoint=_parse_bytes(_get(data, 'checkpoint')),
            terminal=_dec_opt_struct(WorkspaceTerminalRequest, _get(data, 'terminal')),
            terminal_owner=_dec_int(_get(data, 'terminalOwner')),
            terminal_git_ssh_keys=_dec_str_map(_get(data, 'terminalGitSshKeys')),
            git_ssh_known_hosts=_dec_opt_struct(GitSSHKnownHosts, _get(data, 'gitSshKnownHosts')),
            terminal_git_http_credentials=_dec_struct_map(GitHTTPExecutionCredential, _get(data, 'terminalGitHttpCredentials')),
            preview_service=_dec_opt_struct(WorkspacePreviewServiceRequest, _get(data, 'previewService')),
            browser=_dec_opt_struct(BrowserRequest, _get(data, 'browser')),
            workspace_run_id=_dec_string(_get(data, 'workspaceRunId')),
            run_id=_dec_string(_get(data, 'runId')),
            run_status=_dec_string(_get(data, 'runStatus')),
            workspace_layout=_dec_string(_get(data, 'workspaceLayout')),
            operation=_dec_string(_get(data, 'operation')),
            include_host_path=_dec_bool(_get(data, 'includeHostPath')),
            content=_dec_string(_get(data, 'content')),
            expected_sha256=_dec_string(_get(data, 'expectedSha256')),
            path=_dec_string(_get(data, 'path')),
            query=_dec_string(_get(data, 'query')),
            ref=_dec_string(_get(data, 'ref')),
            repositories=[_dec_struct(RepositoryContext, x) for x in _dec_list(_get(data, 'repositories'))],
        )
        return obj


@dataclass
class RunnerWorkspaceResponse:
    payload: Any = None
    host_path: str = ""
    error: str = ""
    code: str = ""
    status: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if _has_raw(self.payload): out['payload'] = _wire_raw(self.payload)
        if self.host_path != "": out['hostPath'] = self.host_path
        if self.error != "": out['error'] = self.error
        if self.code != "": out['code'] = self.code
        if self.status != 0: out['status'] = self.status
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerWorkspaceResponse:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerWorkspaceResponse")
        obj = cls(
            payload=_copy_raw(_get(data, 'payload')),
            host_path=_dec_string(_get(data, 'hostPath')),
            error=_dec_string(_get(data, 'error')),
            code=_dec_string(_get(data, 'code')),
            status=_dec_int(_get(data, 'status')),
        )
        return obj


@dataclass
class RunnerWorkspaceRootSettings:
    path: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['path'] = self.path
        return out

    @classmethod
    def from_wire(cls, data: Any) -> RunnerWorkspaceRootSettings:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type RunnerWorkspaceRootSettings")
        obj = cls(
            path=_dec_string(_get(data, 'path')),
        )
        return obj


@dataclass
class SOPCheckpoint:
    workflow: WorkflowDefinition = field(default_factory=WorkflowDefinition)
    nodes: dict[str, NodeRun | None] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['workflow'] = _wire_struct(self.workflow)
        out['nodes'] = ({k: (vs.to_wire() if vs is not None else None) for k, vs in self.nodes.items()} if self.nodes is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPCheckpoint:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SOPCheckpoint")
        obj = cls(
            workflow=_dec_struct(WorkflowDefinition, _get(data, 'workflow')),
            nodes=_dec_struct_map(NodeRun, _get(data, 'nodes'), pointer=True),
        )
        return obj


@dataclass
class SOPDetectionConfig:
    enabled: bool = False
    model: str = ""
    enabled_at: dt.datetime | None = None
    configured_by: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['enabled'] = self.enabled
        if self.model != "": out['model'] = self.model
        out['enabledAt'] = _wire_time(self.enabled_at)
        if self.configured_by != 0: out['configuredBy'] = self.configured_by
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPDetectionConfig:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SOPDetectionConfig")
        obj = cls(
            enabled=_dec_bool(_get(data, 'enabled')),
            model=_dec_string(_get(data, 'model')),
            enabled_at=_parse_time(_get(data, 'enabledAt')),
            configured_by=_dec_int(_get(data, 'configuredBy')),
        )
        return obj


@dataclass
class SOPPlaybook:
    id: str = ""
    name: str = ""
    default: bool = False
    bindings: list[IssueSOPBinding] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.default: out['default'] = self.default
        if self.bindings: out['bindings'] = _wire_struct_list(self.bindings)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SOPPlaybook:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SOPPlaybook")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            default=_dec_bool(_get(data, 'default')),
            bindings=[_dec_struct(IssueSOPBinding, x) for x in _dec_list(_get(data, 'bindings'))],
        )
        return obj


@dataclass
class SandboxDockerfile:
    content: str = ""
    files: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['content'] = self.content
        if self.files: out['files'] = (dict(self.files) if self.files is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SandboxDockerfile:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SandboxDockerfile")
        obj = cls(
            content=_dec_string(_get(data, 'content')),
            files=_dec_str_map(_get(data, 'files')),
        )
        return obj


@dataclass
class ScheduleExecutionTokens:
    total: int = 0
    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['total'] = self.total
        out['input'] = self.input
        out['output'] = self.output
        out['cacheRead'] = self.cache_read
        out['cacheWrite'] = self.cache_write
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleExecutionTokens:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleExecutionTokens")
        obj = cls(
            total=_dec_int(_get(data, 'total')),
            input=_dec_int(_get(data, 'input')),
            output=_dec_int(_get(data, 'output')),
            cache_read=_dec_int(_get(data, 'cacheRead')),
            cache_write=_dec_int(_get(data, 'cacheWrite')),
        )
        return obj


@dataclass
class ScheduleExecutionWindow:
    total: int = 0
    finished: int = 0
    success: int = 0
    failed: int = 0
    running: int = 0
    avg_ms: int = 0
    metered: int = 0
    tokens: ScheduleExecutionTokens = field(default_factory=ScheduleExecutionTokens)
    avg_tokens: int = 0
    priced: int = 0
    cost_cny: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['total'] = self.total
        out['finished'] = self.finished
        out['success'] = self.success
        out['failed'] = self.failed
        out['running'] = self.running
        out['avgMs'] = self.avg_ms
        out['metered'] = self.metered
        out['tokens'] = _wire_struct(self.tokens)
        out['avgTokens'] = self.avg_tokens
        out['priced'] = self.priced
        out['costCny'] = self.cost_cny
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleExecutionWindow:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleExecutionWindow")
        obj = cls(
            total=_dec_int(_get(data, 'total')),
            finished=_dec_int(_get(data, 'finished')),
            success=_dec_int(_get(data, 'success')),
            failed=_dec_int(_get(data, 'failed')),
            running=_dec_int(_get(data, 'running')),
            avg_ms=_dec_int(_get(data, 'avgMs')),
            metered=_dec_int(_get(data, 'metered')),
            tokens=_dec_struct(ScheduleExecutionTokens, _get(data, 'tokens')),
            avg_tokens=_dec_int(_get(data, 'avgTokens')),
            priced=_dec_int(_get(data, 'priced')),
            cost_cny=_dec_float(_get(data, 'costCny')),
        )
        return obj


@dataclass
class ScheduleJob:
    language: str = ""
    shared_task_id: str = ""
    shared_task_version: int = 0
    parameter_values: dict[str, str] = field(default_factory=dict)
    notifications: list[NotificationBinding] = field(default_factory=list)
    notification_snapshot: list[NotificationBinding] = field(default_factory=list)
    notification_result: str = ""
    id: str = ""
    name: str = ""
    enabled: bool = False
    project_id: str = ""
    source: str = ""
    tapd_workspace_id: str = ""
    tapd_iteration_id: str = ""
    workflow_id: str = ""
    use_issue_workflow: bool = False
    skip_dispatch: bool = False
    issue_statuses: list[str] = field(default_factory=list)
    max_dispatch: int = 0
    interval_sec: int = 0
    cron: str = ""
    assistant_prompt: str = ""
    references: list[AssistantReference] = field(default_factory=list)
    assistant_model: str = ""
    timeout_minutes: int = 0
    session_mode: str = ""
    session_keep: int = 0
    fixed_session_id: str = ""
    owner_user_id: int = 0
    run_as_user_id: int = 0
    run_as_name: str = ""
    last_run_at: dt.datetime | None = None
    enabled_at: dt.datetime | None = None
    next_run_at: dt.datetime | None = None
    last_status: str = ""
    last_error: str = ""
    last_pulled: int = 0
    last_dispatched: int = 0
    last_assistant_message: str = ""
    last_trace_id: str = ""
    last_session_id: str = ""
    last_session_gone: bool = False
    blockers: list[ScheduleJobBlocker] = field(default_factory=list)
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.language != "": out['language'] = self.language
        if self.shared_task_id != "": out['sharedTaskId'] = self.shared_task_id
        if self.shared_task_version != 0: out['sharedTaskVersion'] = self.shared_task_version
        if self.parameter_values: out['parameterValues'] = (dict(self.parameter_values) if self.parameter_values is not None else None)
        if self.notifications: out['notifications'] = _wire_struct_list(self.notifications)
        if self.notification_snapshot: out['notificationSnapshot'] = _wire_struct_list(self.notification_snapshot)
        if self.notification_result != "": out['notificationResult'] = self.notification_result
        out['id'] = self.id
        out['name'] = self.name
        out['enabled'] = self.enabled
        out['projectId'] = self.project_id
        if self.source != "": out['source'] = self.source
        if self.tapd_workspace_id != "": out['tapdWorkspaceId'] = self.tapd_workspace_id
        if self.tapd_iteration_id != "": out['tapdIterationId'] = self.tapd_iteration_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.use_issue_workflow: out['useIssueWorkflow'] = self.use_issue_workflow
        if self.skip_dispatch: out['skipDispatch'] = self.skip_dispatch
        if self.issue_statuses: out['issueStatuses'] = list(self.issue_statuses)
        if self.max_dispatch != 0: out['maxDispatch'] = self.max_dispatch
        out['intervalSec'] = self.interval_sec
        if self.cron != "": out['cron'] = self.cron
        if self.assistant_prompt != "": out['assistantPrompt'] = self.assistant_prompt
        if self.references: out['references'] = _wire_struct_list(self.references)
        if self.assistant_model != "": out['assistantModel'] = self.assistant_model
        if self.timeout_minutes != 0: out['timeoutMinutes'] = self.timeout_minutes
        if self.session_mode != "": out['sessionMode'] = self.session_mode
        if self.session_keep != 0: out['sessionKeep'] = self.session_keep
        if self.fixed_session_id != "": out['fixedSessionId'] = self.fixed_session_id
        if self.owner_user_id != 0: out['ownerUserId'] = self.owner_user_id
        if self.run_as_user_id != 0: out['runAsUserId'] = self.run_as_user_id
        if self.run_as_name != "": out['runAsName'] = self.run_as_name
        out['lastRunAt'] = _wire_time(self.last_run_at)
        out['enabledAt'] = _wire_time(self.enabled_at)
        if self.next_run_at is not None: out['nextRunAt'] = _wire_time_opt(self.next_run_at)
        if self.last_status != "": out['lastStatus'] = self.last_status
        if self.last_error != "": out['lastError'] = self.last_error
        if self.last_pulled != 0: out['lastPulled'] = self.last_pulled
        if self.last_dispatched != 0: out['lastDispatched'] = self.last_dispatched
        if self.last_assistant_message != "": out['lastAssistantMessage'] = self.last_assistant_message
        if self.last_trace_id != "": out['lastTraceId'] = self.last_trace_id
        if self.last_session_id != "": out['lastSessionId'] = self.last_session_id
        if self.last_session_gone: out['lastSessionGone'] = self.last_session_gone
        if self.blockers: out['blockers'] = _wire_struct_list(self.blockers)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleJob:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleJob")
        obj = cls(
            language=_dec_string(_get(data, 'language')),
            shared_task_id=_dec_string(_get(data, 'sharedTaskId')),
            shared_task_version=_dec_int(_get(data, 'sharedTaskVersion')),
            parameter_values=_dec_str_map(_get(data, 'parameterValues')),
            notifications=[_dec_struct(NotificationBinding, x) for x in _dec_list(_get(data, 'notifications'))],
            notification_snapshot=[_dec_struct(NotificationBinding, x) for x in _dec_list(_get(data, 'notificationSnapshot'))],
            notification_result=_dec_string(_get(data, 'notificationResult')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            enabled=_dec_bool(_get(data, 'enabled')),
            project_id=_dec_string(_get(data, 'projectId')),
            source=_dec_string(_get(data, 'source')),
            tapd_workspace_id=_dec_string(_get(data, 'tapdWorkspaceId')),
            tapd_iteration_id=_dec_string(_get(data, 'tapdIterationId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            use_issue_workflow=_dec_bool(_get(data, 'useIssueWorkflow')),
            skip_dispatch=_dec_bool(_get(data, 'skipDispatch')),
            issue_statuses=_dec_str_list(_get(data, 'issueStatuses')),
            max_dispatch=_dec_int(_get(data, 'maxDispatch')),
            interval_sec=_dec_int(_get(data, 'intervalSec')),
            cron=_dec_string(_get(data, 'cron')),
            assistant_prompt=_dec_string(_get(data, 'assistantPrompt')),
            references=[_dec_struct(AssistantReference, x) for x in _dec_list(_get(data, 'references'))],
            assistant_model=_dec_string(_get(data, 'assistantModel')),
            timeout_minutes=_dec_int(_get(data, 'timeoutMinutes')),
            session_mode=_dec_string(_get(data, 'sessionMode')),
            session_keep=_dec_int(_get(data, 'sessionKeep')),
            fixed_session_id=_dec_string(_get(data, 'fixedSessionId')),
            owner_user_id=_dec_int(_get(data, 'ownerUserId')),
            run_as_user_id=_dec_int(_get(data, 'runAsUserId')),
            run_as_name=_dec_string(_get(data, 'runAsName')),
            last_run_at=_parse_time(_get(data, 'lastRunAt')),
            enabled_at=_parse_time(_get(data, 'enabledAt')),
            next_run_at=_parse_time(_get(data, 'nextRunAt')),
            last_status=_dec_string(_get(data, 'lastStatus')),
            last_error=_dec_string(_get(data, 'lastError')),
            last_pulled=_dec_int(_get(data, 'lastPulled')),
            last_dispatched=_dec_int(_get(data, 'lastDispatched')),
            last_assistant_message=_dec_string(_get(data, 'lastAssistantMessage')),
            last_trace_id=_dec_string(_get(data, 'lastTraceId')),
            last_session_id=_dec_string(_get(data, 'lastSessionId')),
            last_session_gone=_dec_bool(_get(data, 'lastSessionGone')),
            blockers=[_dec_struct(ScheduleJobBlocker, x) for x in _dec_list(_get(data, 'blockers'))],
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class ScheduleJobBlocker:
    repository_id: str = ""
    repository_name: str = ""
    integrate_branch: str = ""
    default_branch: str = ""
    conflict_files: list[str] = field(default_factory=list)
    conflict_blocks: list[ConflictBlock] = field(default_factory=list)
    reason: str = ""
    align_run_id: str = ""
    responsible_user_id: int = 0
    since: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['repositoryId'] = self.repository_id
        if self.repository_name != "": out['repositoryName'] = self.repository_name
        if self.integrate_branch != "": out['integrateBranch'] = self.integrate_branch
        if self.default_branch != "": out['defaultBranch'] = self.default_branch
        if self.conflict_files: out['conflictFiles'] = list(self.conflict_files)
        if self.conflict_blocks: out['conflictBlocks'] = _wire_struct_list(self.conflict_blocks)
        out['reason'] = self.reason
        if self.align_run_id != "": out['alignRunId'] = self.align_run_id
        if self.responsible_user_id != 0: out['responsibleUserId'] = self.responsible_user_id
        out['since'] = _wire_time(self.since)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleJobBlocker:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleJobBlocker")
        obj = cls(
            repository_id=_dec_string(_get(data, 'repositoryId')),
            repository_name=_dec_string(_get(data, 'repositoryName')),
            integrate_branch=_dec_string(_get(data, 'integrateBranch')),
            default_branch=_dec_string(_get(data, 'defaultBranch')),
            conflict_files=_dec_str_list(_get(data, 'conflictFiles')),
            conflict_blocks=[_dec_struct(ConflictBlock, x) for x in _dec_list(_get(data, 'conflictBlocks'))],
            reason=_dec_string(_get(data, 'reason')),
            align_run_id=_dec_string(_get(data, 'alignRunId')),
            responsible_user_id=_dec_int(_get(data, 'responsibleUserId')),
            since=_parse_time(_get(data, 'since')),
        )
        return obj


@dataclass
class ScheduleJobExecution:
    id: str = ""
    job_id: str = ""
    job_name: str = ""
    job_kind: str = ""
    project_id: str = ""
    trace_id: str = ""
    trigger_origin: str = ""
    status: str = ""
    error: str = ""
    pulled: int = 0
    dispatched: int = 0
    assistant_message: str = ""
    session_id: str = ""
    runs: list[ScheduleJobExecutionRun] = field(default_factory=list)
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None
    duration_ms: int = 0
    model: str = ""
    usage: TokenUsage | None = None
    cost_cny: float | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['jobId'] = self.job_id
        out['jobName'] = self.job_name
        out['jobKind'] = self.job_kind
        out['projectId'] = self.project_id
        out['traceId'] = self.trace_id
        if self.trigger_origin != "": out['triggerOrigin'] = self.trigger_origin
        out['status'] = self.status
        if self.error != "": out['error'] = self.error
        if self.pulled != 0: out['pulled'] = self.pulled
        if self.dispatched != 0: out['dispatched'] = self.dispatched
        if self.assistant_message != "": out['assistantMessage'] = self.assistant_message
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.runs: out['runs'] = _wire_struct_list(self.runs)
        out['startedAt'] = _wire_time(self.started_at)
        if self.finished_at is not None: out['finishedAt'] = _wire_time_opt(self.finished_at)
        if self.duration_ms != 0: out['durationMs'] = self.duration_ms
        if self.model != "": out['model'] = self.model
        if self.usage is not None: out['usage'] = (self.usage.to_wire() if self.usage is not None else None)
        if self.cost_cny is not None: out['costCny'] = self.cost_cny
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleJobExecution:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleJobExecution")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            job_id=_dec_string(_get(data, 'jobId')),
            job_name=_dec_string(_get(data, 'jobName')),
            job_kind=_dec_string(_get(data, 'jobKind')),
            project_id=_dec_string(_get(data, 'projectId')),
            trace_id=_dec_string(_get(data, 'traceId')),
            trigger_origin=_dec_string(_get(data, 'triggerOrigin')),
            status=_dec_string(_get(data, 'status')),
            error=_dec_string(_get(data, 'error')),
            pulled=_dec_int(_get(data, 'pulled')),
            dispatched=_dec_int(_get(data, 'dispatched')),
            assistant_message=_dec_string(_get(data, 'assistantMessage')),
            session_id=_dec_string(_get(data, 'sessionId')),
            runs=[_dec_struct(ScheduleJobExecutionRun, x) for x in _dec_list(_get(data, 'runs'))],
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
            model=_dec_string(_get(data, 'model')),
            usage=_dec_opt_struct(TokenUsage, _get(data, 'usage')),
            cost_cny=_dec_opt_float(_get(data, 'costCny')),
        )
        return obj


@dataclass
class ScheduleJobExecutionRun:
    issue_id: str = ""
    issue_title: str = ""
    run_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['issueId'] = self.issue_id
        if self.issue_title != "": out['issueTitle'] = self.issue_title
        if self.run_id != "": out['runId'] = self.run_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleJobExecutionRun:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleJobExecutionRun")
        obj = cls(
            issue_id=_dec_string(_get(data, 'issueId')),
            issue_title=_dec_string(_get(data, 'issueTitle')),
            run_id=_dec_string(_get(data, 'runId')),
        )
        return obj


@dataclass
class ScheduleParameter:
    name: str = ""
    label: str = ""
    type: str = ""
    required: bool = False
    default: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['label'] = self.label
        out['type'] = self.type
        out['required'] = self.required
        if self.default != "": out['default'] = self.default
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ScheduleParameter:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ScheduleParameter")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            label=_dec_string(_get(data, 'label')),
            type=_dec_string(_get(data, 'type')),
            required=_dec_bool(_get(data, 'required')),
            default=_dec_string(_get(data, 'default')),
        )
        return obj


@dataclass
class SharedScheduleAsset:
    type: str = ""
    id: str = ""
    project_id: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['type'] = self.type
        out['id'] = self.id
        if self.project_id != "": out['projectId'] = self.project_id
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SharedScheduleAsset:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SharedScheduleAsset")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            id=_dec_string(_get(data, 'id')),
            project_id=_dec_string(_get(data, 'projectId')),
        )
        return obj


@dataclass
class SharedSchedulePublishAsset:
    type: str = ""
    id: str = ""
    name: str = ""
    via: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['type'] = self.type
        out['id'] = self.id
        out['name'] = self.name
        if self.via != "": out['via'] = self.via
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SharedSchedulePublishAsset:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SharedSchedulePublishAsset")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            via=_dec_string(_get(data, 'via')),
        )
        return obj


@dataclass
class SharedSchedulePublishBlocker:
    type: str = ""
    id: str = ""
    name: str = ""
    message: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.type != "": out['type'] = self.type
        if self.id != "": out['id'] = self.id
        if self.name != "": out['name'] = self.name
        out['message'] = self.message
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SharedSchedulePublishBlocker:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SharedSchedulePublishBlocker")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            message=_dec_string(_get(data, 'message')),
        )
        return obj


@dataclass
class SharedSchedulePublishPreview:
    can_publish: bool = False
    auto_shared: list[SharedSchedulePublishAsset] = field(default_factory=list)
    already_shared: list[SharedSchedulePublishAsset] = field(default_factory=list)
    blockers: list[SharedSchedulePublishBlocker] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['canPublish'] = self.can_publish
        out['autoShared'] = _wire_struct_list(self.auto_shared)
        out['alreadyShared'] = _wire_struct_list(self.already_shared)
        out['blockers'] = _wire_struct_list(self.blockers)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SharedSchedulePublishPreview:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SharedSchedulePublishPreview")
        obj = cls(
            can_publish=_dec_bool(_get(data, 'canPublish')),
            auto_shared=[_dec_struct(SharedSchedulePublishAsset, x) for x in _dec_list(_get(data, 'autoShared'))],
            already_shared=[_dec_struct(SharedSchedulePublishAsset, x) for x in _dec_list(_get(data, 'alreadyShared'))],
            blockers=[_dec_struct(SharedSchedulePublishBlocker, x) for x in _dec_list(_get(data, 'blockers'))],
        )
        return obj


@dataclass
class SharedScheduleVersion:
    id: str = ""
    version: int = 0
    source_project_id: str = ""
    source_project_name: str = ""
    source_job_id: str = ""
    name: str = ""
    description: str = ""
    prompt: str = ""
    references: list[AssistantReference] = field(default_factory=list)
    assets: list[SharedScheduleAsset] = field(default_factory=list)
    model: str = ""
    cron: str = ""
    interval_sec: int = 0
    timeout_minutes: int = 0
    parameters: list[ScheduleParameter] = field(default_factory=list)
    change_note: str = ""
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['version'] = self.version
        out['sourceProjectId'] = self.source_project_id
        out['sourceProjectName'] = self.source_project_name
        out['sourceJobId'] = self.source_job_id
        out['name'] = self.name
        out['description'] = self.description
        out['prompt'] = self.prompt
        if self.references: out['references'] = _wire_struct_list(self.references)
        if self.assets: out['assets'] = _wire_struct_list(self.assets)
        out['model'] = self.model
        out['cron'] = self.cron
        out['intervalSec'] = self.interval_sec
        if self.timeout_minutes != 0: out['timeoutMinutes'] = self.timeout_minutes
        out['parameters'] = _wire_struct_list(self.parameters)
        out['changeNote'] = self.change_note
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SharedScheduleVersion:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SharedScheduleVersion")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            version=_dec_int(_get(data, 'version')),
            source_project_id=_dec_string(_get(data, 'sourceProjectId')),
            source_project_name=_dec_string(_get(data, 'sourceProjectName')),
            source_job_id=_dec_string(_get(data, 'sourceJobId')),
            name=_dec_string(_get(data, 'name')),
            description=_dec_string(_get(data, 'description')),
            prompt=_dec_string(_get(data, 'prompt')),
            references=[_dec_struct(AssistantReference, x) for x in _dec_list(_get(data, 'references'))],
            assets=[_dec_struct(SharedScheduleAsset, x) for x in _dec_list(_get(data, 'assets'))],
            model=_dec_string(_get(data, 'model')),
            cron=_dec_string(_get(data, 'cron')),
            interval_sec=_dec_int(_get(data, 'intervalSec')),
            timeout_minutes=_dec_int(_get(data, 'timeoutMinutes')),
            parameters=[_dec_struct(ScheduleParameter, x) for x in _dec_list(_get(data, 'parameters'))],
            change_note=_dec_string(_get(data, 'changeNote')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class SkillDefinition:
    id: str = ""
    name: str = ""
    project_id: str = ""
    shared: bool = False
    description: str = ""
    content: str = ""
    files: dict[str, str] = field(default_factory=dict)
    file_refs: list[SkillFileRef] = field(default_factory=list)
    source: SkillSource | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        if self.project_id != "": out['projectId'] = self.project_id
        if self.shared: out['shared'] = self.shared
        out['description'] = self.description
        if self.content != "": out['content'] = self.content
        if self.files: out['files'] = (dict(self.files) if self.files is not None else None)
        if self.file_refs: out['fileRefs'] = _wire_struct_list(self.file_refs)
        if self.source is not None: out['source'] = (self.source.to_wire() if self.source is not None else None)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SkillDefinition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SkillDefinition")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            project_id=_dec_string(_get(data, 'projectId')),
            shared=_dec_bool(_get(data, 'shared')),
            description=_dec_string(_get(data, 'description')),
            content=_dec_string(_get(data, 'content')),
            files=_dec_str_map(_get(data, 'files')),
            file_refs=[_dec_struct(SkillFileRef, x) for x in _dec_list(_get(data, 'fileRefs'))],
            source=_dec_opt_struct(SkillSource, _get(data, 'source')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class SkillFileRef:
    path: str = ""
    size: int = 0
    sha256: str = ""
    mode: int = 0
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['path'] = self.path
        out['size'] = self.size
        if self.sha256 != "": out['sha256'] = self.sha256
        if self.mode != 0: out['mode'] = self.mode
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SkillFileRef:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SkillFileRef")
        obj = cls(
            path=_dec_string(_get(data, 'path')),
            size=_dec_int(_get(data, 'size')),
            sha256=_dec_string(_get(data, 'sha256')),
            mode=_dec_int(_get(data, 'mode')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class SkillSource:
    provider: str = ""
    namespace: str = ""
    slug: str = ""
    version: str = ""
    homepage: str = ""
    installed_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['provider'] = self.provider
        if self.namespace != "": out['namespace'] = self.namespace
        out['slug'] = self.slug
        out['version'] = self.version
        if self.homepage != "": out['homepage'] = self.homepage
        out['installedAt'] = _wire_time(self.installed_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SkillSource:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SkillSource")
        obj = cls(
            provider=_dec_string(_get(data, 'provider')),
            namespace=_dec_string(_get(data, 'namespace')),
            slug=_dec_string(_get(data, 'slug')),
            version=_dec_string(_get(data, 'version')),
            homepage=_dec_string(_get(data, 'homepage')),
            installed_at=_parse_time(_get(data, 'installedAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class SpaceArtifact:
    id: str = ""
    space_id: str = ""
    kind: str = ""
    title: str = ""
    version: int = 0
    summary: str = ""
    format: str = ""
    body: str = ""
    url: str = ""
    run_id: str = ""
    workflow_id: str = ""
    author_id: int = 0
    author_name: str = ""
    by_ai: bool = False
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['spaceId'] = self.space_id
        out['kind'] = self.kind
        out['title'] = self.title
        out['version'] = self.version
        if self.summary != "": out['summary'] = self.summary
        if self.format != "": out['format'] = self.format
        if self.body != "": out['body'] = self.body
        if self.url != "": out['url'] = self.url
        if self.run_id != "": out['runId'] = self.run_id
        if self.workflow_id != "": out['workflowId'] = self.workflow_id
        if self.author_id != 0: out['authorId'] = self.author_id
        if self.author_name != "": out['authorName'] = self.author_name
        if self.by_ai: out['byAi'] = self.by_ai
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SpaceArtifact:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SpaceArtifact")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            space_id=_dec_string(_get(data, 'spaceId')),
            kind=_dec_string(_get(data, 'kind')),
            title=_dec_string(_get(data, 'title')),
            version=_dec_int(_get(data, 'version')),
            summary=_dec_string(_get(data, 'summary')),
            format=_dec_string(_get(data, 'format')),
            body=_dec_string(_get(data, 'body')),
            url=_dec_string(_get(data, 'url')),
            run_id=_dec_string(_get(data, 'runId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            author_id=_dec_int(_get(data, 'authorId')),
            author_name=_dec_string(_get(data, 'authorName')),
            by_ai=_dec_bool(_get(data, 'byAi')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class SpaceMember:
    space_id: str = ""
    user_id: int = 0
    name: str = ""
    title: str = ""
    added_by: int = 0
    added_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['spaceId'] = self.space_id
        out['userId'] = self.user_id
        out['name'] = self.name
        if self.title != "": out['title'] = self.title
        if self.added_by != 0: out['addedBy'] = self.added_by
        out['addedAt'] = _wire_time(self.added_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SpaceMember:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SpaceMember")
        obj = cls(
            space_id=_dec_string(_get(data, 'spaceId')),
            user_id=_dec_int(_get(data, 'userId')),
            name=_dec_string(_get(data, 'name')),
            title=_dec_string(_get(data, 'title')),
            added_by=_dec_int(_get(data, 'addedBy')),
            added_at=_parse_time(_get(data, 'addedAt')),
        )
        return obj


@dataclass
class SpaceThread:
    id: str = ""
    space_id: str = ""
    title: str = ""
    run_id: str = ""
    message_id: str = ""
    created_by: int = 0
    created_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['spaceId'] = self.space_id
        out['title'] = self.title
        if self.run_id != "": out['runId'] = self.run_id
        if self.message_id != "": out['messageId'] = self.message_id
        if self.created_by != 0: out['createdBy'] = self.created_by
        out['createdAt'] = _wire_time(self.created_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SpaceThread:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SpaceThread")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            space_id=_dec_string(_get(data, 'spaceId')),
            title=_dec_string(_get(data, 'title')),
            run_id=_dec_string(_get(data, 'runId')),
            message_id=_dec_string(_get(data, 'messageId')),
            created_by=_dec_int(_get(data, 'createdBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
        )
        return obj


@dataclass
class SyncConfig:
    playbook_seed_rev: int = 0
    gongfeng_project_id: str = ""
    gongfeng_mcpurl: str = ""
    tapd_workspace_id: str = ""
    tapd_iteration_id: str = ""
    tapdmcpurl: str = ""
    auto_sync_enabled: bool = False
    auto_sync_interval_sec: int = 0
    last_sync_at: dt.datetime | None = None
    last_sync_status: str = ""
    last_sync_error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.playbook_seed_rev != 0: out['playbookSeedRev'] = self.playbook_seed_rev
        out['gongfengProjectId'] = self.gongfeng_project_id
        out['gongfengMcpUrl'] = self.gongfeng_mcpurl
        out['tapdWorkspaceId'] = self.tapd_workspace_id
        out['tapdIterationId'] = self.tapd_iteration_id
        out['tapdMcpUrl'] = self.tapdmcpurl
        out['autoSyncEnabled'] = self.auto_sync_enabled
        out['autoSyncIntervalSec'] = self.auto_sync_interval_sec
        out['lastSyncAt'] = _wire_time(self.last_sync_at)
        out['lastSyncStatus'] = self.last_sync_status
        if self.last_sync_error != "": out['lastSyncError'] = self.last_sync_error
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SyncConfig:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SyncConfig")
        obj = cls(
            playbook_seed_rev=_dec_int(_get(data, 'playbookSeedRev')),
            gongfeng_project_id=_dec_string(_get(data, 'gongfengProjectId')),
            gongfeng_mcpurl=_dec_string(_get(data, 'gongfengMcpUrl')),
            tapd_workspace_id=_dec_string(_get(data, 'tapdWorkspaceId')),
            tapd_iteration_id=_dec_string(_get(data, 'tapdIterationId')),
            tapdmcpurl=_dec_string(_get(data, 'tapdMcpUrl')),
            auto_sync_enabled=_dec_bool(_get(data, 'autoSyncEnabled')),
            auto_sync_interval_sec=_dec_int(_get(data, 'autoSyncIntervalSec')),
            last_sync_at=_parse_time(_get(data, 'lastSyncAt')),
            last_sync_status=_dec_string(_get(data, 'lastSyncStatus')),
            last_sync_error=_dec_string(_get(data, 'lastSyncError')),
        )
        return obj


@dataclass
class SyncLog:
    id: str = ""
    direction: str = ""
    source: str = ""
    action: str = ""
    status: str = ""
    count: int = 0
    project_id: str = ""
    message: str = ""
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['direction'] = self.direction
        out['source'] = self.source
        out['action'] = self.action
        out['status'] = self.status
        out['count'] = self.count
        if self.project_id != "": out['projectId'] = self.project_id
        if self.message != "": out['message'] = self.message
        out['startedAt'] = _wire_time(self.started_at)
        out['finishedAt'] = _wire_time(self.finished_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> SyncLog:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type SyncLog")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            direction=_dec_string(_get(data, 'direction')),
            source=_dec_string(_get(data, 'source')),
            action=_dec_string(_get(data, 'action')),
            status=_dec_string(_get(data, 'status')),
            count=_dec_int(_get(data, 'count')),
            project_id=_dec_string(_get(data, 'projectId')),
            message=_dec_string(_get(data, 'message')),
            started_at=_parse_time(_get(data, 'startedAt')),
            finished_at=_parse_time(_get(data, 'finishedAt')),
        )
        return obj


@dataclass
class Task:
    id: str = ""
    issue_id: str = ""
    agent_id: str = ""
    workflow_id: str = ""
    run_id: str = ""
    status: str = ""
    dispatch_mode: str = ""
    schedule_job_id: str = ""
    trigger_origin: str = ""
    repository: RepositoryContext = field(default_factory=RepositoryContext)
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['issueId'] = self.issue_id
        out['agentId'] = self.agent_id
        out['workflowId'] = self.workflow_id
        out['runId'] = self.run_id
        out['status'] = self.status
        if self.dispatch_mode != "": out['dispatchMode'] = self.dispatch_mode
        if self.schedule_job_id != "": out['scheduleJobId'] = self.schedule_job_id
        if self.trigger_origin != "": out['triggerOrigin'] = self.trigger_origin
        out['repository'] = _wire_struct(self.repository)
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> Task:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type Task")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            issue_id=_dec_string(_get(data, 'issueId')),
            agent_id=_dec_string(_get(data, 'agentId')),
            workflow_id=_dec_string(_get(data, 'workflowId')),
            run_id=_dec_string(_get(data, 'runId')),
            status=_dec_string(_get(data, 'status')),
            dispatch_mode=_dec_string(_get(data, 'dispatchMode')),
            schedule_job_id=_dec_string(_get(data, 'scheduleJobId')),
            trigger_origin=_dec_string(_get(data, 'triggerOrigin')),
            repository=_dec_struct(RepositoryContext, _get(data, 'repository')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class TelemetryEvent:
    spec_version: str = ""
    id: str = ""
    run_id: str = ""
    node_id: str = ""
    sequence: int = 0
    timestamp: dt.datetime | None = None
    category: str = ""
    name: str = ""
    phase: str = ""
    level: str = ""
    message: str = ""
    provider: str = ""
    model: str = ""
    session_id: str = ""
    tool_call_id: str = ""
    parent_id: str = ""
    usage: TokenUsage | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    source: TelemetrySource = field(default_factory=TelemetrySource)
    context: TelemetryContext = field(default_factory=TelemetryContext)
    metrics: list[MetricPoint] = field(default_factory=list)
    tool: ToolObservation | None = None
    model_operation: ModelObservation | None = None
    error: ErrorObservation | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['specVersion'] = self.spec_version
        out['id'] = self.id
        out['runId'] = self.run_id
        if self.node_id != "": out['nodeId'] = self.node_id
        out['sequence'] = self.sequence
        out['timestamp'] = _wire_time(self.timestamp)
        out['category'] = self.category
        out['name'] = self.name
        if self.phase != "": out['phase'] = self.phase
        if self.level != "": out['level'] = self.level
        if self.message != "": out['message'] = self.message
        if self.provider != "": out['provider'] = self.provider
        if self.model != "": out['model'] = self.model
        if self.session_id != "": out['sessionId'] = self.session_id
        if self.tool_call_id != "": out['toolCallId'] = self.tool_call_id
        if self.parent_id != "": out['parentId'] = self.parent_id
        if self.usage is not None: out['usage'] = (self.usage.to_wire() if self.usage is not None else None)
        if self.attributes: out['attributes'] = (dict(self.attributes) if self.attributes is not None else None)
        out['source'] = _wire_struct(self.source)
        out['context'] = _wire_struct(self.context)
        if self.metrics: out['metrics'] = _wire_struct_list(self.metrics)
        if self.tool is not None: out['tool'] = (self.tool.to_wire() if self.tool is not None else None)
        if self.model_operation is not None: out['modelOperation'] = (self.model_operation.to_wire() if self.model_operation is not None else None)
        if self.error is not None: out['error'] = (self.error.to_wire() if self.error is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> TelemetryEvent:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type TelemetryEvent")
        obj = cls(
            spec_version=_dec_string(_get(data, 'specVersion')),
            id=_dec_string(_get(data, 'id')),
            run_id=_dec_string(_get(data, 'runId')),
            node_id=_dec_string(_get(data, 'nodeId')),
            sequence=_dec_int(_get(data, 'sequence')),
            timestamp=_parse_time(_get(data, 'timestamp')),
            category=_dec_string(_get(data, 'category')),
            name=_dec_string(_get(data, 'name')),
            phase=_dec_string(_get(data, 'phase')),
            level=_dec_string(_get(data, 'level')),
            message=_dec_string(_get(data, 'message')),
            provider=_dec_string(_get(data, 'provider')),
            model=_dec_string(_get(data, 'model')),
            session_id=_dec_string(_get(data, 'sessionId')),
            tool_call_id=_dec_string(_get(data, 'toolCallId')),
            parent_id=_dec_string(_get(data, 'parentId')),
            usage=_dec_opt_struct(TokenUsage, _get(data, 'usage')),
            attributes=_dec_any_map(_get(data, 'attributes')),
            source=_dec_struct(TelemetrySource, _get(data, 'source')),
            context=_dec_struct(TelemetryContext, _get(data, 'context')),
            metrics=[_dec_struct(MetricPoint, x) for x in _dec_list(_get(data, 'metrics'))],
            tool=_dec_opt_struct(ToolObservation, _get(data, 'tool')),
            model_operation=_dec_opt_struct(ModelObservation, _get(data, 'modelOperation')),
            error=_dec_opt_struct(ErrorObservation, _get(data, 'error')),
        )
        return obj


@dataclass
class TenantCandidate:
    tenant_key: str = ""
    event_id: str = ""
    received_at: dt.datetime | None = None
    credential_version: int = 0
    conflict: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['tenantKey'] = self.tenant_key
        if self.event_id != "": out['eventId'] = self.event_id
        out['receivedAt'] = _wire_time(self.received_at)
        out['credentialVersion'] = self.credential_version
        if self.conflict != "": out['conflict'] = self.conflict
        return out

    @classmethod
    def from_wire(cls, data: Any) -> TenantCandidate:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type TenantCandidate")
        obj = cls(
            tenant_key=_dec_string(_get(data, 'tenantKey')),
            event_id=_dec_string(_get(data, 'eventId')),
            received_at=_parse_time(_get(data, 'receivedAt')),
            credential_version=_dec_int(_get(data, 'credentialVersion')),
            conflict=_dec_string(_get(data, 'conflict')),
        )
        return obj


@dataclass
class TokenPrice:
    currency: str = ""
    input: float = 0
    output: float = 0
    cache_read: float = 0
    cache_write: float = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['Currency'] = self.currency
        out['Input'] = self.input
        out['Output'] = self.output
        out['CacheRead'] = self.cache_read
        out['CacheWrite'] = self.cache_write
        return out

    @classmethod
    def from_wire(cls, data: Any) -> TokenPrice:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type TokenPrice")
        obj = cls(
            currency=_dec_string(_get(data, 'Currency')),
            input=_dec_float(_get(data, 'Input')),
            output=_dec_float(_get(data, 'Output')),
            cache_read=_dec_float(_get(data, 'CacheRead')),
            cache_write=_dec_float(_get(data, 'CacheWrite')),
        )
        return obj


@dataclass
class ToolObservation:
    name: str = ""
    command: str = ""
    operation: str = ""
    call_id: str = ""
    success: bool | None = None
    duration_ms: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        if self.command != "": out['command'] = self.command
        if self.operation != "": out['operation'] = self.operation
        if self.call_id != "": out['callId'] = self.call_id
        if self.success is not None: out['success'] = self.success
        if self.duration_ms != 0: out['durationMs'] = self.duration_ms
        return out

    @classmethod
    def from_wire(cls, data: Any) -> ToolObservation:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type ToolObservation")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            command=_dec_string(_get(data, 'command')),
            operation=_dec_string(_get(data, 'operation')),
            call_id=_dec_string(_get(data, 'callId')),
            success=_dec_opt_bool(_get(data, 'success')),
            duration_ms=_dec_int(_get(data, 'durationMs')),
        )
        return obj


@dataclass
class User:
    assistant_defaults: AssistantDefaults = field(default_factory=AssistantDefaults)
    codex_api_key: str = ""
    codex_api_key_configured: bool = False
    codex_base_url: str = ""
    claude_code_api_key: str = ""
    claude_code_api_key_configured: bool = False
    claude_code_auth_mode: str = ""
    claude_code_base_url: str = ""
    codex_models: list[CLIModel] = field(default_factory=list)
    claude_code_models: list[CLIModel] = field(default_factory=list)
    agent_cli_credentials: dict[str, AgentCLICredential] = field(default_factory=dict)
    id: int = 0
    staff_id: int = 0
    login_name: str = ""
    chinese_name: str = ""
    dept_id: int = 0
    dept_name: str = ""
    platform_role: str = ""
    git_token: str = ""
    git_hub_credential_configured: bool = False
    git_token_oauth: bool = False
    git_ssh_key_configured: bool = False
    git_http_credentials_configured: bool = False
    gongfeng_refresh_token: str = ""
    gongfeng_token_expires_at: dt.datetime | None = None
    code_buddy_api_key: str = ""
    code_buddy_api_key_configured: bool = False
    code_buddy_base_url: str = ""
    code_buddy_internet_environment: str = ""
    code_buddy_models: list[CLIModel] = field(default_factory=list)
    disabled_at: dt.datetime | None = None
    disabled_by: str = ""
    created_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.codex_api_key != "": out['codexApiKey'] = self.codex_api_key
        if self.codex_api_key_configured: out['codexApiKeyConfigured'] = self.codex_api_key_configured
        if self.codex_base_url != "": out['codexBaseUrl'] = self.codex_base_url
        if self.claude_code_api_key != "": out['claudeCodeApiKey'] = self.claude_code_api_key
        if self.claude_code_api_key_configured: out['claudeCodeApiKeyConfigured'] = self.claude_code_api_key_configured
        if self.claude_code_auth_mode != "": out['claudeCodeAuthMode'] = self.claude_code_auth_mode
        if self.claude_code_base_url != "": out['claudeCodeBaseUrl'] = self.claude_code_base_url
        if self.codex_models: out['codexModels'] = _wire_struct_list(self.codex_models)
        if self.claude_code_models: out['claudeCodeModels'] = _wire_struct_list(self.claude_code_models)
        if self.agent_cli_credentials: out['agentCliCredentials'] = ({k: _wire_struct(vs) for k, vs in self.agent_cli_credentials.items()} if self.agent_cli_credentials is not None else None)
        out['id'] = self.id
        out['staffId'] = self.staff_id
        out['loginName'] = self.login_name
        out['chineseName'] = self.chinese_name
        out['deptId'] = self.dept_id
        out['deptName'] = self.dept_name
        if self.platform_role != "": out['platformRole'] = self.platform_role
        if self.git_token != "": out['gitToken'] = self.git_token
        if self.git_hub_credential_configured: out['gitHubCredentialConfigured'] = self.git_hub_credential_configured
        if self.git_token_oauth: out['gitTokenOAuth'] = self.git_token_oauth
        if self.git_ssh_key_configured: out['gitSshKeyConfigured'] = self.git_ssh_key_configured
        if self.git_http_credentials_configured: out['gitHttpCredentialsConfigured'] = self.git_http_credentials_configured
        if self.code_buddy_api_key != "": out['codeBuddyApiKey'] = self.code_buddy_api_key
        if self.code_buddy_api_key_configured: out['codeBuddyApiKeyConfigured'] = self.code_buddy_api_key_configured
        if self.code_buddy_base_url != "": out['codeBuddyBaseUrl'] = self.code_buddy_base_url
        if self.code_buddy_internet_environment != "": out['codeBuddyInternetEnvironment'] = self.code_buddy_internet_environment
        if self.code_buddy_models: out['codeBuddyModels'] = _wire_struct_list(self.code_buddy_models)
        if self.disabled_at is not None: out['disabledAt'] = _wire_time_opt(self.disabled_at)
        if self.disabled_by != "": out['disabledBy'] = self.disabled_by
        out['createdAt'] = _wire_time(self.created_at)
        out['updatedAt'] = _wire_time(self.updated_at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> User:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type User")
        obj = cls(
            codex_api_key=_dec_string(_get(data, 'codexApiKey')),
            codex_api_key_configured=_dec_bool(_get(data, 'codexApiKeyConfigured')),
            codex_base_url=_dec_string(_get(data, 'codexBaseUrl')),
            claude_code_api_key=_dec_string(_get(data, 'claudeCodeApiKey')),
            claude_code_api_key_configured=_dec_bool(_get(data, 'claudeCodeApiKeyConfigured')),
            claude_code_auth_mode=_dec_string(_get(data, 'claudeCodeAuthMode')),
            claude_code_base_url=_dec_string(_get(data, 'claudeCodeBaseUrl')),
            codex_models=[_dec_struct(CLIModel, x) for x in _dec_list(_get(data, 'codexModels'))],
            claude_code_models=[_dec_struct(CLIModel, x) for x in _dec_list(_get(data, 'claudeCodeModels'))],
            agent_cli_credentials=_dec_struct_map(AgentCLICredential, _get(data, 'agentCliCredentials')),
            id=_dec_int(_get(data, 'id')),
            staff_id=_dec_int(_get(data, 'staffId')),
            login_name=_dec_string(_get(data, 'loginName')),
            chinese_name=_dec_string(_get(data, 'chineseName')),
            dept_id=_dec_int(_get(data, 'deptId')),
            dept_name=_dec_string(_get(data, 'deptName')),
            platform_role=_dec_string(_get(data, 'platformRole')),
            git_token=_dec_string(_get(data, 'gitToken')),
            git_hub_credential_configured=_dec_bool(_get(data, 'gitHubCredentialConfigured')),
            git_token_oauth=_dec_bool(_get(data, 'gitTokenOAuth')),
            git_ssh_key_configured=_dec_bool(_get(data, 'gitSshKeyConfigured')),
            git_http_credentials_configured=_dec_bool(_get(data, 'gitHttpCredentialsConfigured')),
            code_buddy_api_key=_dec_string(_get(data, 'codeBuddyApiKey')),
            code_buddy_api_key_configured=_dec_bool(_get(data, 'codeBuddyApiKeyConfigured')),
            code_buddy_base_url=_dec_string(_get(data, 'codeBuddyBaseUrl')),
            code_buddy_internet_environment=_dec_string(_get(data, 'codeBuddyInternetEnvironment')),
            code_buddy_models=[_dec_struct(CLIModel, x) for x in _dec_list(_get(data, 'codeBuddyModels'))],
            disabled_at=_parse_time(_get(data, 'disabledAt')),
            disabled_by=_dec_string(_get(data, 'disabledBy')),
            created_at=_parse_time(_get(data, 'createdAt')),
            updated_at=_parse_time(_get(data, 'updatedAt')),
        )
        return obj


@dataclass
class VerificationGate:
    id: str = ""
    name: str = ""
    mode: str = ""
    stage: str = ""
    commands: list[str] = field(default_factory=list)
    required: bool = False
    on_failure: str = ""
    execution_scope: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['name'] = self.name
        out['mode'] = self.mode
        if self.stage != "": out['stage'] = self.stage
        if self.commands: out['commands'] = list(self.commands)
        out['required'] = self.required
        if self.on_failure != "": out['onFailure'] = self.on_failure
        if self.execution_scope != "": out['executionScope'] = self.execution_scope
        return out

    @classmethod
    def from_wire(cls, data: Any) -> VerificationGate:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type VerificationGate")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            name=_dec_string(_get(data, 'name')),
            mode=_dec_string(_get(data, 'mode')),
            stage=_dec_string(_get(data, 'stage')),
            commands=_dec_str_list(_get(data, 'commands')),
            required=_dec_bool(_get(data, 'required')),
            on_failure=_dec_string(_get(data, 'onFailure')),
            execution_scope=_dec_string(_get(data, 'executionScope')),
        )
        return obj


@dataclass
class WorkBranchNaming:
    mode: str = ""
    prefix: str = ""
    executor_id: str = ""
    model: str = ""
    prompt: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['mode'] = self.mode
        if self.prefix != "": out['prefix'] = self.prefix
        if self.executor_id != "": out['executorId'] = self.executor_id
        if self.model != "": out['model'] = self.model
        if self.prompt != "": out['prompt'] = self.prompt
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkBranchNaming:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkBranchNaming")
        obj = cls(
            mode=_dec_string(_get(data, 'mode')),
            prefix=_dec_string(_get(data, 'prefix')),
            executor_id=_dec_string(_get(data, 'executorId')),
            model=_dec_string(_get(data, 'model')),
            prompt=_dec_string(_get(data, 'prompt')),
        )
        return obj


@dataclass
class WorkerEnvelope:
    spec_version: str = ""
    type: str = ""
    observation: TelemetryEvent | None = None
    log: LogRecord | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['specVersion'] = self.spec_version
        out['type'] = self.type
        if self.observation is not None: out['observation'] = (self.observation.to_wire() if self.observation is not None else None)
        if self.log is not None: out['log'] = (self.log.to_wire() if self.log is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkerEnvelope:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkerEnvelope")
        obj = cls(
            spec_version=_dec_string(_get(data, 'specVersion')),
            type=_dec_string(_get(data, 'type')),
            observation=_dec_opt_struct(TelemetryEvent, _get(data, 'observation')),
            log=_dec_opt_struct(LogRecord, _get(data, 'log')),
        )
        return obj


@dataclass
class WorkflowCondition:
    type: str = ""
    values: list[str] = field(default_factory=list)
    artifact: str = ""
    pointer: str = ""
    equals: Any = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['type'] = self.type
        if self.values: out['values'] = list(self.values)
        if self.artifact != "": out['artifact'] = self.artifact
        if self.pointer != "": out['pointer'] = self.pointer
        if _has_raw(self.equals): out['equals'] = _wire_raw(self.equals)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowCondition:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowCondition")
        obj = cls(
            type=_dec_string(_get(data, 'type')),
            values=_dec_str_list(_get(data, 'values')),
            artifact=_dec_string(_get(data, 'artifact')),
            pointer=_dec_string(_get(data, 'pointer')),
            equals=_copy_raw(_get(data, 'equals')),
        )
        return obj


@dataclass
class WorkflowEdge:
    id: str = ""
    source: str = ""
    target: str = ""
    when: str = ""
    condition: WorkflowCondition | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        out['source'] = self.source
        out['target'] = self.target
        out['when'] = self.when
        if self.condition is not None: out['condition'] = (self.condition.to_wire() if self.condition is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowEdge:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowEdge")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            source=_dec_string(_get(data, 'source')),
            target=_dec_string(_get(data, 'target')),
            when=_dec_string(_get(data, 'when')),
            condition=_dec_opt_struct(WorkflowCondition, _get(data, 'condition')),
        )
        return obj


@dataclass
class WorkflowMetrics:
    workflow_id: str = ""
    total_runs: int = 0
    active_runs: int = 0
    waiting_runs: int = 0
    succeeded_runs: int = 0
    failed_runs: int = 0
    cancelled_runs: int = 0
    reworked_runs: int = 0
    closure_rate: float = 0
    success_rate: float = 0
    rework_rate: float = 0
    average_duration: int = 0
    total_tokens: int = 0
    total_tool_calls: int = 0
    total_artifacts: int = 0
    last_run_at: dt.datetime | None = None
    last_run_status: str = ""
    recent_runs: list[RunSummary] = field(default_factory=list)
    node_metrics: list[WorkflowNodeMetric] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['workflowId'] = self.workflow_id
        out['totalRuns'] = self.total_runs
        out['activeRuns'] = self.active_runs
        out['waitingRuns'] = self.waiting_runs
        out['succeededRuns'] = self.succeeded_runs
        out['failedRuns'] = self.failed_runs
        out['cancelledRuns'] = self.cancelled_runs
        out['reworkedRuns'] = self.reworked_runs
        out['closureRate'] = self.closure_rate
        out['successRate'] = self.success_rate
        out['reworkRate'] = self.rework_rate
        out['averageDurationMs'] = self.average_duration
        out['totalTokens'] = self.total_tokens
        out['totalToolCalls'] = self.total_tool_calls
        out['totalArtifacts'] = self.total_artifacts
        if self.last_run_at is not None: out['lastRunAt'] = _wire_time_opt(self.last_run_at)
        if self.last_run_status != "": out['lastRunStatus'] = self.last_run_status
        if self.recent_runs: out['recentRuns'] = _wire_struct_list(self.recent_runs)
        if self.node_metrics: out['nodeMetrics'] = _wire_struct_list(self.node_metrics)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowMetrics:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowMetrics")
        obj = cls(
            workflow_id=_dec_string(_get(data, 'workflowId')),
            total_runs=_dec_int(_get(data, 'totalRuns')),
            active_runs=_dec_int(_get(data, 'activeRuns')),
            waiting_runs=_dec_int(_get(data, 'waitingRuns')),
            succeeded_runs=_dec_int(_get(data, 'succeededRuns')),
            failed_runs=_dec_int(_get(data, 'failedRuns')),
            cancelled_runs=_dec_int(_get(data, 'cancelledRuns')),
            reworked_runs=_dec_int(_get(data, 'reworkedRuns')),
            closure_rate=_dec_float(_get(data, 'closureRate')),
            success_rate=_dec_float(_get(data, 'successRate')),
            rework_rate=_dec_float(_get(data, 'reworkRate')),
            average_duration=_dec_int(_get(data, 'averageDurationMs')),
            total_tokens=_dec_int(_get(data, 'totalTokens')),
            total_tool_calls=_dec_int(_get(data, 'totalToolCalls')),
            total_artifacts=_dec_int(_get(data, 'totalArtifacts')),
            last_run_at=_parse_time(_get(data, 'lastRunAt')),
            last_run_status=_dec_string(_get(data, 'lastRunStatus')),
            recent_runs=[_dec_struct(RunSummary, x) for x in _dec_list(_get(data, 'recentRuns'))],
            node_metrics=[_dec_struct(WorkflowNodeMetric, x) for x in _dec_list(_get(data, 'nodeMetrics'))],
        )
        return obj


@dataclass
class WorkflowNodeMetric:
    node_id: str = ""
    name: str = ""
    executions: int = 0
    succeeded: int = 0
    failed: int = 0
    waiting: int = 0
    reworks: int = 0
    success_rate: float = 0
    average_duration: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['nodeId'] = self.node_id
        out['name'] = self.name
        out['executions'] = self.executions
        out['succeeded'] = self.succeeded
        out['failed'] = self.failed
        out['waiting'] = self.waiting
        out['reworks'] = self.reworks
        out['successRate'] = self.success_rate
        out['averageDurationMs'] = self.average_duration
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowNodeMetric:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowNodeMetric")
        obj = cls(
            node_id=_dec_string(_get(data, 'nodeId')),
            name=_dec_string(_get(data, 'name')),
            executions=_dec_int(_get(data, 'executions')),
            succeeded=_dec_int(_get(data, 'succeeded')),
            failed=_dec_int(_get(data, 'failed')),
            waiting=_dec_int(_get(data, 'waiting')),
            reworks=_dec_int(_get(data, 'reworks')),
            success_rate=_dec_float(_get(data, 'successRate')),
            average_duration=_dec_int(_get(data, 'averageDurationMs')),
        )
        return obj


@dataclass
class WorkflowRequirement:
    key: str = ""
    node_id: str = ""
    label: str = ""
    hint: str = ""
    setup: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['key'] = self.key
        if self.node_id != "": out['nodeId'] = self.node_id
        out['label'] = self.label
        if self.hint != "": out['hint'] = self.hint
        if self.setup != "": out['setup'] = self.setup
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowRequirement:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowRequirement")
        obj = cls(
            key=_dec_string(_get(data, 'key')),
            node_id=_dec_string(_get(data, 'nodeId')),
            label=_dec_string(_get(data, 'label')),
            hint=_dec_string(_get(data, 'hint')),
            setup=_dec_string(_get(data, 'setup')),
        )
        return obj


@dataclass
class WorkflowSharing:
    by: str = ""
    at: dt.datetime | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.by != "": out['by'] = self.by
        out['at'] = _wire_time(self.at)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkflowSharing:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkflowSharing")
        obj = cls(
            by=_dec_string(_get(data, 'by')),
            at=_parse_time(_get(data, 'at')),
        )
        return obj


@dataclass
class WorkspaceArtifactFile:
    path: str = ""
    content: str = ""
    sha256: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['path'] = self.path
        out['content'] = self.content
        out['sha256'] = self.sha256
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspaceArtifactFile:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspaceArtifactFile")
        obj = cls(
            path=_dec_string(_get(data, 'path')),
            content=_dec_string(_get(data, 'content')),
            sha256=_dec_string(_get(data, 'sha256')),
        )
        return obj


@dataclass
class WorkspaceCheckpointTransfer:
    id: str = ""
    size: int = 0
    sha256: str = ""
    offset: int = 0
    data: bytes | None = None

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if self.id != "": out['id'] = self.id
        if self.size != 0: out['size'] = self.size
        if self.sha256 != "": out['sha256'] = self.sha256
        if self.offset != 0: out['offset'] = self.offset
        if self.data: out['data'] = _wire_bytes(self.data)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspaceCheckpointTransfer:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspaceCheckpointTransfer")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            size=_dec_int(_get(data, 'size')),
            sha256=_dec_string(_get(data, 'sha256')),
            offset=_dec_int(_get(data, 'offset')),
            data=_parse_bytes(_get(data, 'data')),
        )
        return obj


@dataclass
class WorkspaceImageBuildProgress:
    id: str = ""
    step: str = ""
    done: bool = False
    failed: bool = False

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['id'] = self.id
        if self.step != "": out['step'] = self.step
        if self.done: out['done'] = self.done
        if self.failed: out['failed'] = self.failed
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspaceImageBuildProgress:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspaceImageBuildProgress")
        obj = cls(
            id=_dec_string(_get(data, 'id')),
            step=_dec_string(_get(data, 'step')),
            done=_dec_bool(_get(data, 'done')),
            failed=_dec_bool(_get(data, 'failed')),
        )
        return obj


@dataclass
class WorkspacePreviewServiceRequest:
    operation: str = ""
    name: str = ""
    command: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['operation'] = self.operation
        out['name'] = self.name
        if self.command != "": out['command'] = self.command
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspacePreviewServiceRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspacePreviewServiceRequest")
        obj = cls(
            operation=_dec_string(_get(data, 'operation')),
            name=_dec_string(_get(data, 'name')),
            command=_dec_string(_get(data, 'command')),
        )
        return obj


@dataclass
class WorkspacePreviewServiceState:
    name: str = ""
    status: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['name'] = self.name
        out['status'] = self.status
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspacePreviewServiceState:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspacePreviewServiceState")
        obj = cls(
            name=_dec_string(_get(data, 'name')),
            status=_dec_string(_get(data, 'status')),
        )
        return obj


@dataclass
class WorkspaceRestoreStatus:
    status: str = ""
    started_at: dt.datetime | None = None
    error: str = ""

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['status'] = self.status
        if self.started_at is not None: out['startedAt'] = _wire_time_opt(self.started_at)
        if self.error != "": out['error'] = self.error
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspaceRestoreStatus:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspaceRestoreStatus")
        obj = cls(
            status=_dec_string(_get(data, 'status')),
            started_at=_parse_time(_get(data, 'startedAt')),
            error=_dec_string(_get(data, 'error')),
        )
        return obj


@dataclass
class WorkspaceTerminalRequest:
    expires_at: dt.datetime | None = None
    operation: str = ""
    id: str = ""
    data: str = ""
    cols: int = 0
    rows: int = 0

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['expiresAt'] = _wire_time(self.expires_at)
        out['operation'] = self.operation
        if self.id != "": out['id'] = self.id
        if self.data != "": out['data'] = self.data
        if self.cols != 0: out['cols'] = self.cols
        if self.rows != 0: out['rows'] = self.rows
        return out

    @classmethod
    def from_wire(cls, data: Any) -> WorkspaceTerminalRequest:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type WorkspaceTerminalRequest")
        obj = cls(
            expires_at=_parse_time(_get(data, 'expiresAt')),
            operation=_dec_string(_get(data, 'operation')),
            id=_dec_string(_get(data, 'id')),
            data=_dec_string(_get(data, 'data')),
            cols=_dec_int(_get(data, 'cols')),
            rows=_dec_int(_get(data, 'rows')),
        )
        return obj


@dataclass
class artifactMRCandidate:
    pass


@dataclass
class npmPackageJSON:
    dependencies: dict[str, str] = field(default_factory=dict)
    dev_dependencies: dict[str, str] = field(default_factory=dict)
    peer_dependencies: dict[str, str] = field(default_factory=dict)
    scripts: dict[str, str] = field(default_factory=dict)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        out['dependencies'] = (dict(self.dependencies) if self.dependencies is not None else None)
        out['devDependencies'] = (dict(self.dev_dependencies) if self.dev_dependencies is not None else None)
        out['peerDependencies'] = (dict(self.peer_dependencies) if self.peer_dependencies is not None else None)
        out['scripts'] = (dict(self.scripts) if self.scripts is not None else None)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> npmPackageJSON:
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise _JSONDecodeError(f"cannot unmarshal {type(data).__name__} into Go value of type npmPackageJSON")
        obj = cls(
            dependencies=_dec_str_map(_get(data, 'dependencies')),
            dev_dependencies=_dec_str_map(_get(data, 'devDependencies')),
            peer_dependencies=_dec_str_map(_get(data, 'peerDependencies')),
            scripts=_dec_str_map(_get(data, 'scripts')),
        )
        return obj


@dataclass
class runRecoveryError:
    pass



_MODEL_SOURCES: dict[str, str] = {
    'AINotificationContent': 'notification_template',
    'APIToken': 'user',
    'AdapterDescriptor': 'observability',
    'AgentAssetBundle': 'assets',
    'AgentCLICredential': 'user',
    'AgentLoopPolicy': 'agent',
    'AgentDefinition': 'agent',
    'AgentHook': 'agent',
    'AnalyticsSessionUsage': 'analytics',
    'AnalyticsActivity': 'analytics',
    'AnalyticsActivityPoint': 'analytics',
    'AnalyticsBreakdown': 'analytics',
    'AnalyticsCodingOutcome': 'analytics_dashboard',
    'AnalyticsCoverage': 'analytics',
    'AnalyticsSOPPerformance': 'analytics_dashboard',
    'AnalyticsDashboard': 'analytics_dashboard',
    'AnalyticsDashboardPoint': 'analytics_dashboard',
    'AnalyticsPhaseSamples': 'analytics',
    'AnalyticsDelivery': 'analytics',
    'AnalyticsDeliverySummary': 'analytics',
    'AnalyticsDemoSummary': 'analytics',
    'AnalyticsFailure': 'analytics',
    'AnalyticsFilter': 'analytics',
    'AnalyticsHumanCounts': 'analytics_dashboard',
    'AnalyticsInterventionNode': 'analytics_dashboard',
    'AnalyticsInterventionPoint': 'analytics_dashboard',
    'AnalyticsMRMerge': 'analytics',
    'AnalyticsPhaseEvidence': 'analytics',
    'AnalyticsProjectUsage': 'analytics',
    'AnalyticsRunTrace': 'analytics',
    'AnalyticsSummary': 'analytics',
    'AnalyticsSnapshot': 'analytics',
    'AnalyticsTokenUsagePoint': 'analytics',
    'AnalyticsTrendPoint': 'analytics',
    'AnalyticsUserUsage': 'analytics',
    'AnalyticsWeekHourCell': 'analytics',
    'AnalyticsWorkflowVersion': 'analytics',
    'ApprovalReviewAPIConfig': 'assistant_preferences',
    'Artifact': 'run',
    'ArtifactBlob': 'artifact_blob',
    'ArtifactContract': 'workflow',
    'ArtifactRef': 'space',
    'AssetVersion': 'evolution',
    'AssistantActivityEvent': 'assistant',
    'AssistantActivityPage': 'assistant_activity',
    'AssistantAssetRef': 'assistant',
    'AssistantAttachment': 'assistant',
    'AssistantCLIAttempt': 'assistant_diagnostics',
    'AssistantDefaults': 'assistant_preferences',
    'AssistantDiagnosticAssessment': 'assistant_diagnostics',
    'AssistantDiagnosticEnvironment': 'assistant_diagnostics',
    'AssistantDiagnosticEvent': 'assistant_diagnostics',
    'AssistantDiagnosticProcess': 'assistant_diagnostics',
    'AssistantDiagnosticTermination': 'assistant_diagnostics',
    'AssistantDiagnosticTool': 'assistant_diagnostics',
    'AssistantDiagnostics': 'assistant_diagnostics',
    'AssistantExecutionTarget': 'assistant',
    'AssistantFailure': 'assistant_diagnostics',
    'AssistantGeneration': 'assistant_generation',
    'AssistantGenerationEvent': 'assistant_generation',
    'AssistantMessage': 'assistant',
    'AssistantNativeApproval': 'assistant',
    'AssistantPageElement': 'assistant',
    'AssistantParticipant': 'assistant',
    'AssistantPreferences': 'assistant_preferences',
    'AssistantProjectCredentialObservation': 'assistant',
    'AssistantReference': 'assistant',
    'AssistantSession': 'assistant',
    'AssistantSteer': 'assistant_generation',
    'AssistantStreamSnapshot': 'assistant_generation',
    'AssistantTask': 'assistant',
    'BotBindingChallenge': 'bot_identity',
    'BotChat': 'notification',
    'BotChatOrigin': 'bot_clarify',
    'BotClarifyAnswer': 'bot_clarify',
    'BotClarifyPending': 'bot_clarify',
    'BotClarifyQuestion': 'bot_clarify',
    'BotClarifySession': 'bot_clarify',
    'BotConnection': 'bot_interaction',
    'BotConversation': 'bot_interaction',
    'BotDraftSOP': 'bot_identity',
    'BotDraftSOPOption': 'bot_identity',
    'BotInteraction': 'bot_interaction',
    'BotMentions': 'notification',
    'BotPendingDraft': 'bot_identity',
    'BotUserBinding': 'bot_identity',
    'BranchMRQuery': 'delivery_mr',
    'BrowserElement': 'runner_workspace',
    'BrowserHTTPRequest': 'runner_workspace',
    'BrowserHTTPResponse': 'runner_workspace',
    'BrowserInputEvent': 'runner_workspace',
    'ElementRect': 'assistant',
    'BrowserInspection': 'runner_workspace',
    'BrowserPoint': 'runner_workspace',
    'BrowserRequest': 'runner_workspace',
    'BrowserSnapshot': 'runner_workspace',
    'BrowserState': 'runner_workspace',
    'BrowserTab': 'runner_workspace',
    'BusinessDeliveryMetrics': 'business_domain',
    'BusinessDeliveryTrendPoint': 'business_domain',
    'BusinessDomain': 'business_domain',
    'BusinessDomainAssignment': 'business_domain',
    'BusinessDomainProjectUsage': 'business_domain',
    'BusinessDomainReport': 'business_domain',
    'BusinessDomainUsage': 'business_domain',
    'CLIModel': 'user',
    'ChatMember': 'room',
    'ChatMessage': 'room',
    'ChatRoom': 'room',
    'ChatRoomView': 'room',
    'ClarificationAssessment': 'issue',
    'ClarificationInput': 'observability',
    'ClarificationMessage': 'issue',
    'ClarificationQuestion': 'issue',
    'ConflictBlock': 'sync',
    'ConnectorFieldSpec': 'knowledge',
    'ConnectorTypeMeta': 'knowledge',
    'DefinitionRevision': 'workflow',
    'DeliveryMR': 'delivery_mr',
    'DockerfileDefinition': 'assets',
    'ErrorObservation': 'observability',
    'EvoArmStats': 'evolution',
    'EvoSOPAssertion': 'evolution',
    'EvoAssertionBacktest': 'evolution',
    'EvoAssertionResult': 'evolution',
    'EvoAssetHealth': 'evolution',
    'EvoAssetOverride': 'evolution',
    'EvoAssetRef': 'evolution',
    'EvoBudgetConfig': 'evolution',
    'EvoBudgetStatus': 'evolution',
    'EvoCanary': 'evolution',
    'EvoChangePoint': 'evolution',
    'EvoChangeReview': 'evolution',
    'EvoClusterOccurrence': 'evolution',
    'EvoFinding': 'evolution',
    'EvoSOPDetectionSetting': 'evolution',
    'EvoOverview': 'evolution',
    'EvoPolicy': 'evolution',
    'EvoReplaySummary': 'evolution',
    'EvoProposal': 'evolution',
    'EvoQueueItem': 'evolution',
    'EvoRefineAttempt': 'evolution',
    'EvoReplay': 'evolution',
    'EvoReplayMeasurements': 'evolution',
    'EvoRunAssertionReport': 'evolution',
    'EvoRunProcessScore': 'evolution',
    'EvoSOPAssetRef': 'evolution',
    'EvoSOPChangeFile': 'evolution',
    'EvoSOPMetrics': 'evolution',
    'EvoSOPDetail': 'evolution',
    'EvoSOPExternalEdit': 'evolution',
    'EvoSOPGrayRound': 'evolution',
    'EvoSOPGrayRunEvent': 'evolution',
    'EvoSOPPolicy': 'evolution',
    'EvoSOPProblemItem': 'evolution',
    'EvoSOPScoreBaseline': 'evolution',
    'EvoSOPSummary': 'evolution',
    'EvoSOPVersionPoint': 'evolution',
    'EvoSample': 'evolution',
    'EvoScoreDeduction': 'evolution',
    'EvoSemanticCheckItem': 'evolution',
    'EvoSemanticComparison': 'evolution',
    'EvoSignal': 'evolution',
    'EvoSignalCluster': 'evolution',
    'EvoTriage': 'evolution',
    'EvoWatch': 'evolution',
    'ExecutorDefinition': 'agent',
    'ExternalRef': 'issue',
    'GateFinding': 'run',
    'GateResult': 'run',
    'GitHTTPCredential': 'user',
    'GitHTTPCredentialSecret': 'user',
    'GitHTTPEndpoint': 'https_host',
    'GitHTTPExecutionCredential': 'user',
    'GitSSHKey': 'user',
    'GitSSHKnownHosts': 'runner_workspace',
    'GongfengMRRef': 'mr',
    'GongfengRepoInfo': 'project',
    'GroupCompletion': 'group_completion',
    'GroupPlanItem': 'group_plan',
    'GroupSOPHandoff': 'workflow',
    'TokenUsage': 'run',
    'NodeRun': 'run',
    'Position': 'workflow',
    'WorkflowNode': 'workflow',
    'GroupTaskHistory': 'workflow',
    'HumanDecision': 'issue',
    'HumanInterventionPoint': 'agent',
    'InsightWorkflow': 'insights',
    'InsightExecution': 'insights',
    'InsightSource': 'insights',
    'InsightUsage': 'insights',
    'Issue': 'issue',
    'IssueComment': 'issue',
    'IssueFieldChange': 'issue',
    'IssueOperation': 'issue',
    'IssuePrerequisite': 'issue_dependency',
    'IssueSOPBinding': 'issue_sop',
    'KnowledgeCandidate': 'knowledge_legacy',
    'KnowledgeCitationSource': 'knowledge_ref',
    'KnowledgeCitedDocMark': 'knowledge_usage',
    'KnowledgeConnectorConfig': 'knowledge',
    'KnowledgeConnector': 'knowledge',
    'KnowledgeConnectorSecret': 'knowledge',
    'KnowledgeConnectorUsage': 'knowledge_usage',
    'KnowledgeDocumentUsage': 'knowledge_usage',
    'KnowledgeDocumentUsageDelta': 'knowledge_usage',
    'KnowledgeEvidence': 'knowledge_ref',
    'KnowledgeRead': 'knowledge_ref',
    'KnowledgeRef': 'knowledge_ref',
    'KnowledgeSettings': 'knowledge_legacy',
    'KnowledgeSubmission': 'knowledge_legacy',
    'KnowledgeUsageCaller': 'knowledge_usage',
    'KnowledgeUsageCallerSummary': 'knowledge_usage',
    'KnowledgeUsageDelta': 'knowledge_usage',
    'KnowledgeUsageEvent': 'knowledge_usage',
    'KnowledgeUsageEventFilter': 'knowledge_usage',
    'KnowledgeUsageEventPage': 'knowledge_usage',
    'KnowledgeUsageSummary': 'knowledge_usage',
    'TelemetryContext': 'observability',
    'TelemetrySource': 'observability',
    'LogRecord': 'observability',
    'MCPFileRef': 'assets',
    'MCPServerDefinition': 'assets',
    'MRDeliveryKey': 'mr_delivery',
    'MRDeliveryState': 'mr_delivery',
    'MetricPoint': 'observability',
    'ModelObservation': 'observability',
    'NodeApprovers': 'approvers',
    'NodeDecisionExpectation': 'issue',
    'NotificationBinding': 'notification',
    'NotificationBot': 'notification',
    'NotificationContext': 'notification_template',
    'NotificationDelivery': 'notification',
    'NotificationReportRequest': 'notification',
    'ObservabilitySpec': 'observability',
    'PlatformRunnerStatus': 'runner',
    'PlatformSettings': 'platform_settings',
    'PreviewContract': 'preview',
    'PreviewRepository': 'repository_preview',
    'PreviewSession': 'preview',
    'RunEvalPolicy': 'run_eval',
    'Project': 'project',
    'ProjectCredential': 'project_credential',
    'ProjectCredentialInput': 'project_credential',
    'ProjectCredentialVariableInput': 'project_credential',
    'ProjectJoinRequest': 'project_join_request',
    'ProjectMember': 'project',
    'RejectRequest': 'issue',
    'Repository': 'project',
    'RepositoryContext': 'project',
    'RepositoryPreviewBuild': 'repository_preview',
    'RequirementBranch': 'requirement',
    'RequirementConversation': 'requirement',
    'RequirementLane': 'requirement',
    'RequirementNodeStage': 'requirement',
    'RequirementOverall': 'requirement',
    'RequirementSnapshot': 'requirement',
    'RequirementSpace': 'space',
    'RequirementStage': 'requirement',
    'RouteDecision': 'run',
    'RuleDefinition': 'assets',
    'WorkflowDefinition': 'workflow',
    'Run': 'run',
    'RunAssetPin': 'evolution',
    'RunEvalCatalog': 'run_eval',
    'RunEvalCatalogAgent': 'run_eval',
    'RunEvalCatalogNode': 'run_eval',
    'RunEvalDigestEvent': 'run_eval',
    'RunEvalDimension': 'run_eval',
    'RunEvalErrorFact': 'run_eval',
    'RunEvalFacts': 'run_eval',
    'RunEvalFinding': 'run_eval',
    'RunEvalNodeFact': 'run_eval',
    'RunEvalRecommendation': 'run_eval',
    'RunEvalResult': 'run_eval',
    'RunEvalRecord': 'run_eval',
    'RunEvalToolRepeat': 'run_eval',
    'RunEvent': 'run',
    'RunExecutionInterval': 'run_timing',
    'RunPreview': 'preview',
    'RunSummary': 'workflow',
    'RunTiming': 'run_timing',
    'Runner': 'runner',
    'RunnerAlignResult': 'runner',
    'RunnerCLIStateRequirement': 'runner',
    'RunnerHeartbeat': 'runner',
    'RunnerInputFile': 'runner',
    'RunnerIntegrationResult': 'runner',
    'RunnerInvocation': 'runner',
    'RunnerLoad': 'runner',
    'RunnerMaintenanceRequest': 'runner_workspace',
    'RunnerMaintenanceResult': 'runner_workspace',
    'RunnerPreviewArchiveSpec': 'preview',
    'RunnerRepository': 'runner',
    'RunnerRuntime': 'runner',
    'RunnerSandboxRequirements': 'runner',
    'SandboxProfile': 'assets',
    'RunnerSandboxSpec': 'runner',
    'RunnerTask': 'runner',
    'RunnerTaskEvent': 'runner',
    'RunnerTaskOutputs': 'runner',
    'RunnerToolRequest': 'runner_workspace',
    'RunnerToolResponse': 'runner_workspace',
    'RunnerWorkBranchHead': 'runner',
    'RunnerWorkspaceFacts': 'runner',
    'RunnerWorkspaceRequest': 'runner_workspace',
    'RunnerWorkspaceResponse': 'runner_workspace',
    'RunnerWorkspaceRootSettings': 'runner_workspace',
    'SOPCheckpoint': 'workflow',
    'SOPDetectionConfig': 'run_eval',
    'SOPPlaybook': 'issue_sop',
    'SandboxDockerfile': 'assets',
    'ScheduleExecutionTokens': 'schedule_execution',
    'ScheduleExecutionWindow': 'schedule_execution',
    'ScheduleJob': 'sync',
    'ScheduleJobBlocker': 'sync',
    'ScheduleJobExecution': 'schedule_execution',
    'ScheduleJobExecutionRun': 'schedule_execution',
    'ScheduleParameter': 'shared_schedule',
    'SharedScheduleAsset': 'shared_schedule',
    'SharedSchedulePublishAsset': 'shared_schedule',
    'SharedSchedulePublishBlocker': 'shared_schedule',
    'SharedSchedulePublishPreview': 'shared_schedule',
    'SharedScheduleVersion': 'shared_schedule',
    'SkillDefinition': 'assets',
    'SkillFileRef': 'assets',
    'SkillSource': 'assets',
    'SpaceArtifact': 'space',
    'SpaceMember': 'space',
    'SpaceThread': 'space',
    'SyncConfig': 'sync',
    'SyncLog': 'sync',
    'Task': 'task',
    'TelemetryEvent': 'run',
    'TenantCandidate': 'notification',
    'TokenPrice': 'token_pricing',
    'ToolObservation': 'observability',
    'User': 'user',
    'VerificationGate': 'workflow',
    'WorkBranchNaming': 'work_branch',
    'WorkerEnvelope': 'observability',
    'WorkflowCondition': 'workflow',
    'WorkflowEdge': 'workflow',
    'WorkflowMetrics': 'workflow',
    'WorkflowNodeMetric': 'workflow',
    'WorkflowRequirement': 'workflow',
    'WorkflowSharing': 'workflow',
    'WorkspaceArtifactFile': 'runner_workspace',
    'WorkspaceCheckpointTransfer': 'runner_workspace',
    'WorkspaceImageBuildProgress': 'runner_workspace',
    'WorkspacePreviewServiceRequest': 'workspace_preview_service',
    'WorkspacePreviewServiceState': 'workspace_preview_service',
    'WorkspaceRestoreStatus': 'runner_workspace',
    'WorkspaceTerminalRequest': 'runner_workspace',
    'artifactMRCandidate': 'delivery_mr',
    'npmPackageJSON': 'preview_detect',
    'runRecoveryError': 'run_recovery',
}

_MODEL_CLASSES: dict[str, type] = {name: cls for name, cls in list(globals().items()) if isinstance(cls, type) and hasattr(cls, 'to_wire')}


_CLASS_DEFAULTS.update({
    'AINotificationContent': AINotificationContent,
    'APIToken': APIToken,
    'AdapterDescriptor': AdapterDescriptor,
    'AgentAssetBundle': AgentAssetBundle,
    'AgentCLICredential': AgentCLICredential,
    'AgentLoopPolicy': AgentLoopPolicy,
    'AgentDefinition': AgentDefinition,
    'AgentHook': AgentHook,
    'AnalyticsSessionUsage': AnalyticsSessionUsage,
    'AnalyticsActivity': AnalyticsActivity,
    'AnalyticsActivityPoint': AnalyticsActivityPoint,
    'AnalyticsBreakdown': AnalyticsBreakdown,
    'AnalyticsCodingOutcome': AnalyticsCodingOutcome,
    'AnalyticsCoverage': AnalyticsCoverage,
    'AnalyticsSOPPerformance': AnalyticsSOPPerformance,
    'AnalyticsDashboard': AnalyticsDashboard,
    'AnalyticsDashboardPoint': AnalyticsDashboardPoint,
    'AnalyticsPhaseSamples': AnalyticsPhaseSamples,
    'AnalyticsDelivery': AnalyticsDelivery,
    'AnalyticsDeliverySummary': AnalyticsDeliverySummary,
    'AnalyticsDemoSummary': AnalyticsDemoSummary,
    'AnalyticsFailure': AnalyticsFailure,
    'AnalyticsFilter': AnalyticsFilter,
    'AnalyticsHumanCounts': AnalyticsHumanCounts,
    'AnalyticsInterventionNode': AnalyticsInterventionNode,
    'AnalyticsInterventionPoint': AnalyticsInterventionPoint,
    'AnalyticsMRMerge': AnalyticsMRMerge,
    'AnalyticsPhaseEvidence': AnalyticsPhaseEvidence,
    'AnalyticsProjectUsage': AnalyticsProjectUsage,
    'AnalyticsRunTrace': AnalyticsRunTrace,
    'AnalyticsSummary': AnalyticsSummary,
    'AnalyticsSnapshot': AnalyticsSnapshot,
    'AnalyticsTokenUsagePoint': AnalyticsTokenUsagePoint,
    'AnalyticsTrendPoint': AnalyticsTrendPoint,
    'AnalyticsUserUsage': AnalyticsUserUsage,
    'AnalyticsWeekHourCell': AnalyticsWeekHourCell,
    'AnalyticsWorkflowVersion': AnalyticsWorkflowVersion,
    'ApprovalReviewAPIConfig': ApprovalReviewAPIConfig,
    'Artifact': Artifact,
    'ArtifactBlob': ArtifactBlob,
    'ArtifactContract': ArtifactContract,
    'ArtifactRef': ArtifactRef,
    'AssetVersion': AssetVersion,
    'AssistantActivityEvent': AssistantActivityEvent,
    'AssistantActivityPage': AssistantActivityPage,
    'AssistantAssetRef': AssistantAssetRef,
    'AssistantAttachment': AssistantAttachment,
    'AssistantCLIAttempt': AssistantCLIAttempt,
    'AssistantDefaults': AssistantDefaults,
    'AssistantDiagnosticAssessment': AssistantDiagnosticAssessment,
    'AssistantDiagnosticEnvironment': AssistantDiagnosticEnvironment,
    'AssistantDiagnosticEvent': AssistantDiagnosticEvent,
    'AssistantDiagnosticProcess': AssistantDiagnosticProcess,
    'AssistantDiagnosticTermination': AssistantDiagnosticTermination,
    'AssistantDiagnosticTool': AssistantDiagnosticTool,
    'AssistantDiagnostics': AssistantDiagnostics,
    'AssistantExecutionTarget': AssistantExecutionTarget,
    'AssistantFailure': AssistantFailure,
    'AssistantGeneration': AssistantGeneration,
    'AssistantGenerationEvent': AssistantGenerationEvent,
    'AssistantMessage': AssistantMessage,
    'AssistantNativeApproval': AssistantNativeApproval,
    'AssistantPageElement': AssistantPageElement,
    'AssistantParticipant': AssistantParticipant,
    'AssistantPreferences': AssistantPreferences,
    'AssistantProjectCredentialObservation': AssistantProjectCredentialObservation,
    'AssistantReference': AssistantReference,
    'AssistantSession': AssistantSession,
    'AssistantSteer': AssistantSteer,
    'AssistantStreamSnapshot': AssistantStreamSnapshot,
    'AssistantTask': AssistantTask,
    'BotBindingChallenge': BotBindingChallenge,
    'BotChat': BotChat,
    'BotChatOrigin': BotChatOrigin,
    'BotClarifyAnswer': BotClarifyAnswer,
    'BotClarifyPending': BotClarifyPending,
    'BotClarifyQuestion': BotClarifyQuestion,
    'BotClarifySession': BotClarifySession,
    'BotConnection': BotConnection,
    'BotConversation': BotConversation,
    'BotDraftSOP': BotDraftSOP,
    'BotDraftSOPOption': BotDraftSOPOption,
    'BotInteraction': BotInteraction,
    'BotMentions': BotMentions,
    'BotPendingDraft': BotPendingDraft,
    'BotUserBinding': BotUserBinding,
    'BranchMRQuery': BranchMRQuery,
    'BrowserElement': BrowserElement,
    'BrowserHTTPRequest': BrowserHTTPRequest,
    'BrowserHTTPResponse': BrowserHTTPResponse,
    'BrowserInputEvent': BrowserInputEvent,
    'ElementRect': ElementRect,
    'BrowserInspection': BrowserInspection,
    'BrowserPoint': BrowserPoint,
    'BrowserRequest': BrowserRequest,
    'BrowserSnapshot': BrowserSnapshot,
    'BrowserState': BrowserState,
    'BrowserTab': BrowserTab,
    'BusinessDeliveryMetrics': BusinessDeliveryMetrics,
    'BusinessDeliveryTrendPoint': BusinessDeliveryTrendPoint,
    'BusinessDomain': BusinessDomain,
    'BusinessDomainAssignment': BusinessDomainAssignment,
    'BusinessDomainProjectUsage': BusinessDomainProjectUsage,
    'BusinessDomainReport': BusinessDomainReport,
    'BusinessDomainUsage': BusinessDomainUsage,
    'CLIModel': CLIModel,
    'ChatMember': ChatMember,
    'ChatMessage': ChatMessage,
    'ChatRoom': ChatRoom,
    'ChatRoomView': ChatRoomView,
    'ClarificationAssessment': ClarificationAssessment,
    'ClarificationInput': ClarificationInput,
    'ClarificationMessage': ClarificationMessage,
    'ClarificationQuestion': ClarificationQuestion,
    'ConflictBlock': ConflictBlock,
    'ConnectorFieldSpec': ConnectorFieldSpec,
    'ConnectorTypeMeta': ConnectorTypeMeta,
    'DefinitionRevision': DefinitionRevision,
    'DeliveryMR': DeliveryMR,
    'DockerfileDefinition': DockerfileDefinition,
    'ErrorObservation': ErrorObservation,
    'EvoArmStats': EvoArmStats,
    'EvoSOPAssertion': EvoSOPAssertion,
    'EvoAssertionBacktest': EvoAssertionBacktest,
    'EvoAssertionResult': EvoAssertionResult,
    'EvoAssetHealth': EvoAssetHealth,
    'EvoAssetOverride': EvoAssetOverride,
    'EvoAssetRef': EvoAssetRef,
    'EvoBudgetConfig': EvoBudgetConfig,
    'EvoBudgetStatus': EvoBudgetStatus,
    'EvoCanary': EvoCanary,
    'EvoChangePoint': EvoChangePoint,
    'EvoChangeReview': EvoChangeReview,
    'EvoClusterOccurrence': EvoClusterOccurrence,
    'EvoFinding': EvoFinding,
    'EvoSOPDetectionSetting': EvoSOPDetectionSetting,
    'EvoOverview': EvoOverview,
    'EvoPolicy': EvoPolicy,
    'EvoReplaySummary': EvoReplaySummary,
    'EvoProposal': EvoProposal,
    'EvoQueueItem': EvoQueueItem,
    'EvoRefineAttempt': EvoRefineAttempt,
    'EvoReplay': EvoReplay,
    'EvoReplayMeasurements': EvoReplayMeasurements,
    'EvoRunAssertionReport': EvoRunAssertionReport,
    'EvoRunProcessScore': EvoRunProcessScore,
    'EvoSOPAssetRef': EvoSOPAssetRef,
    'EvoSOPChangeFile': EvoSOPChangeFile,
    'EvoSOPMetrics': EvoSOPMetrics,
    'EvoSOPDetail': EvoSOPDetail,
    'EvoSOPExternalEdit': EvoSOPExternalEdit,
    'EvoSOPGrayRound': EvoSOPGrayRound,
    'EvoSOPGrayRunEvent': EvoSOPGrayRunEvent,
    'EvoSOPPolicy': EvoSOPPolicy,
    'EvoSOPProblemItem': EvoSOPProblemItem,
    'EvoSOPScoreBaseline': EvoSOPScoreBaseline,
    'EvoSOPSummary': EvoSOPSummary,
    'EvoSOPVersionPoint': EvoSOPVersionPoint,
    'EvoSample': EvoSample,
    'EvoScoreDeduction': EvoScoreDeduction,
    'EvoSemanticCheckItem': EvoSemanticCheckItem,
    'EvoSemanticComparison': EvoSemanticComparison,
    'EvoSignal': EvoSignal,
    'EvoSignalCluster': EvoSignalCluster,
    'EvoTriage': EvoTriage,
    'EvoWatch': EvoWatch,
    'ExecutorDefinition': ExecutorDefinition,
    'ExternalRef': ExternalRef,
    'GateFinding': GateFinding,
    'GateResult': GateResult,
    'GitHTTPCredential': GitHTTPCredential,
    'GitHTTPCredentialSecret': GitHTTPCredentialSecret,
    'GitHTTPEndpoint': GitHTTPEndpoint,
    'GitHTTPExecutionCredential': GitHTTPExecutionCredential,
    'GitSSHKey': GitSSHKey,
    'GitSSHKnownHosts': GitSSHKnownHosts,
    'GongfengMRRef': GongfengMRRef,
    'GongfengRepoInfo': GongfengRepoInfo,
    'GroupCompletion': GroupCompletion,
    'GroupPlanItem': GroupPlanItem,
    'GroupSOPHandoff': GroupSOPHandoff,
    'TokenUsage': TokenUsage,
    'NodeRun': NodeRun,
    'Position': Position,
    'WorkflowNode': WorkflowNode,
    'GroupTaskHistory': GroupTaskHistory,
    'HumanDecision': HumanDecision,
    'HumanInterventionPoint': HumanInterventionPoint,
    'InsightWorkflow': InsightWorkflow,
    'InsightExecution': InsightExecution,
    'InsightSource': InsightSource,
    'InsightUsage': InsightUsage,
    'Issue': Issue,
    'IssueComment': IssueComment,
    'IssueFieldChange': IssueFieldChange,
    'IssueOperation': IssueOperation,
    'IssuePrerequisite': IssuePrerequisite,
    'IssueSOPBinding': IssueSOPBinding,
    'KnowledgeCandidate': KnowledgeCandidate,
    'KnowledgeCitationSource': KnowledgeCitationSource,
    'KnowledgeCitedDocMark': KnowledgeCitedDocMark,
    'KnowledgeConnectorConfig': KnowledgeConnectorConfig,
    'KnowledgeConnector': KnowledgeConnector,
    'KnowledgeConnectorSecret': KnowledgeConnectorSecret,
    'KnowledgeConnectorUsage': KnowledgeConnectorUsage,
    'KnowledgeDocumentUsage': KnowledgeDocumentUsage,
    'KnowledgeDocumentUsageDelta': KnowledgeDocumentUsageDelta,
    'KnowledgeEvidence': KnowledgeEvidence,
    'KnowledgeRead': KnowledgeRead,
    'KnowledgeRef': KnowledgeRef,
    'KnowledgeSettings': KnowledgeSettings,
    'KnowledgeSubmission': KnowledgeSubmission,
    'KnowledgeUsageCaller': KnowledgeUsageCaller,
    'KnowledgeUsageCallerSummary': KnowledgeUsageCallerSummary,
    'KnowledgeUsageDelta': KnowledgeUsageDelta,
    'KnowledgeUsageEvent': KnowledgeUsageEvent,
    'KnowledgeUsageEventFilter': KnowledgeUsageEventFilter,
    'KnowledgeUsageEventPage': KnowledgeUsageEventPage,
    'KnowledgeUsageSummary': KnowledgeUsageSummary,
    'TelemetryContext': TelemetryContext,
    'TelemetrySource': TelemetrySource,
    'LogRecord': LogRecord,
    'MCPFileRef': MCPFileRef,
    'MCPServerDefinition': MCPServerDefinition,
    'MRDeliveryKey': MRDeliveryKey,
    'MRDeliveryState': MRDeliveryState,
    'MetricPoint': MetricPoint,
    'ModelObservation': ModelObservation,
    'NodeApprovers': NodeApprovers,
    'NodeDecisionExpectation': NodeDecisionExpectation,
    'NotificationBinding': NotificationBinding,
    'NotificationBot': NotificationBot,
    'NotificationContext': NotificationContext,
    'NotificationDelivery': NotificationDelivery,
    'NotificationReportRequest': NotificationReportRequest,
    'ObservabilitySpec': ObservabilitySpec,
    'PlatformRunnerStatus': PlatformRunnerStatus,
    'PlatformSettings': PlatformSettings,
    'PreviewContract': PreviewContract,
    'PreviewRepository': PreviewRepository,
    'PreviewSession': PreviewSession,
    'RunEvalPolicy': RunEvalPolicy,
    'Project': Project,
    'ProjectCredential': ProjectCredential,
    'ProjectCredentialInput': ProjectCredentialInput,
    'ProjectCredentialVariableInput': ProjectCredentialVariableInput,
    'ProjectJoinRequest': ProjectJoinRequest,
    'ProjectMember': ProjectMember,
    'RejectRequest': RejectRequest,
    'Repository': Repository,
    'RepositoryContext': RepositoryContext,
    'RepositoryPreviewBuild': RepositoryPreviewBuild,
    'RequirementBranch': RequirementBranch,
    'RequirementConversation': RequirementConversation,
    'RequirementLane': RequirementLane,
    'RequirementNodeStage': RequirementNodeStage,
    'RequirementOverall': RequirementOverall,
    'RequirementSnapshot': RequirementSnapshot,
    'RequirementSpace': RequirementSpace,
    'RequirementStage': RequirementStage,
    'RouteDecision': RouteDecision,
    'RuleDefinition': RuleDefinition,
    'WorkflowDefinition': WorkflowDefinition,
    'Run': Run,
    'RunAssetPin': RunAssetPin,
    'RunEvalCatalog': RunEvalCatalog,
    'RunEvalCatalogAgent': RunEvalCatalogAgent,
    'RunEvalCatalogNode': RunEvalCatalogNode,
    'RunEvalDigestEvent': RunEvalDigestEvent,
    'RunEvalDimension': RunEvalDimension,
    'RunEvalErrorFact': RunEvalErrorFact,
    'RunEvalFacts': RunEvalFacts,
    'RunEvalFinding': RunEvalFinding,
    'RunEvalNodeFact': RunEvalNodeFact,
    'RunEvalRecommendation': RunEvalRecommendation,
    'RunEvalResult': RunEvalResult,
    'RunEvalRecord': RunEvalRecord,
    'RunEvalToolRepeat': RunEvalToolRepeat,
    'RunEvent': RunEvent,
    'RunExecutionInterval': RunExecutionInterval,
    'RunPreview': RunPreview,
    'RunSummary': RunSummary,
    'RunTiming': RunTiming,
    'Runner': Runner,
    'RunnerAlignResult': RunnerAlignResult,
    'RunnerCLIStateRequirement': RunnerCLIStateRequirement,
    'RunnerHeartbeat': RunnerHeartbeat,
    'RunnerInputFile': RunnerInputFile,
    'RunnerIntegrationResult': RunnerIntegrationResult,
    'RunnerInvocation': RunnerInvocation,
    'RunnerLoad': RunnerLoad,
    'RunnerMaintenanceRequest': RunnerMaintenanceRequest,
    'RunnerMaintenanceResult': RunnerMaintenanceResult,
    'RunnerPreviewArchiveSpec': RunnerPreviewArchiveSpec,
    'RunnerRepository': RunnerRepository,
    'RunnerRuntime': RunnerRuntime,
    'RunnerSandboxRequirements': RunnerSandboxRequirements,
    'SandboxProfile': SandboxProfile,
    'RunnerSandboxSpec': RunnerSandboxSpec,
    'RunnerTask': RunnerTask,
    'RunnerTaskEvent': RunnerTaskEvent,
    'RunnerTaskOutputs': RunnerTaskOutputs,
    'RunnerToolRequest': RunnerToolRequest,
    'RunnerToolResponse': RunnerToolResponse,
    'RunnerWorkBranchHead': RunnerWorkBranchHead,
    'RunnerWorkspaceFacts': RunnerWorkspaceFacts,
    'RunnerWorkspaceRequest': RunnerWorkspaceRequest,
    'RunnerWorkspaceResponse': RunnerWorkspaceResponse,
    'RunnerWorkspaceRootSettings': RunnerWorkspaceRootSettings,
    'SOPCheckpoint': SOPCheckpoint,
    'SOPDetectionConfig': SOPDetectionConfig,
    'SOPPlaybook': SOPPlaybook,
    'SandboxDockerfile': SandboxDockerfile,
    'ScheduleExecutionTokens': ScheduleExecutionTokens,
    'ScheduleExecutionWindow': ScheduleExecutionWindow,
    'ScheduleJob': ScheduleJob,
    'ScheduleJobBlocker': ScheduleJobBlocker,
    'ScheduleJobExecution': ScheduleJobExecution,
    'ScheduleJobExecutionRun': ScheduleJobExecutionRun,
    'ScheduleParameter': ScheduleParameter,
    'SharedScheduleAsset': SharedScheduleAsset,
    'SharedSchedulePublishAsset': SharedSchedulePublishAsset,
    'SharedSchedulePublishBlocker': SharedSchedulePublishBlocker,
    'SharedSchedulePublishPreview': SharedSchedulePublishPreview,
    'SharedScheduleVersion': SharedScheduleVersion,
    'SkillDefinition': SkillDefinition,
    'SkillFileRef': SkillFileRef,
    'SkillSource': SkillSource,
    'SpaceArtifact': SpaceArtifact,
    'SpaceMember': SpaceMember,
    'SpaceThread': SpaceThread,
    'SyncConfig': SyncConfig,
    'SyncLog': SyncLog,
    'Task': Task,
    'TelemetryEvent': TelemetryEvent,
    'TenantCandidate': TenantCandidate,
    'TokenPrice': TokenPrice,
    'ToolObservation': ToolObservation,
    'User': User,
    'VerificationGate': VerificationGate,
    'WorkBranchNaming': WorkBranchNaming,
    'WorkerEnvelope': WorkerEnvelope,
    'WorkflowCondition': WorkflowCondition,
    'WorkflowEdge': WorkflowEdge,
    'WorkflowMetrics': WorkflowMetrics,
    'WorkflowNodeMetric': WorkflowNodeMetric,
    'WorkflowRequirement': WorkflowRequirement,
    'WorkflowSharing': WorkflowSharing,
    'WorkspaceArtifactFile': WorkspaceArtifactFile,
    'WorkspaceCheckpointTransfer': WorkspaceCheckpointTransfer,
    'WorkspaceImageBuildProgress': WorkspaceImageBuildProgress,
    'WorkspacePreviewServiceRequest': WorkspacePreviewServiceRequest,
    'WorkspacePreviewServiceState': WorkspacePreviewServiceState,
    'WorkspaceRestoreStatus': WorkspaceRestoreStatus,
    'WorkspaceTerminalRequest': WorkspaceTerminalRequest,
    'artifactMRCandidate': artifactMRCandidate,
    'npmPackageJSON': npmPackageJSON,
    'runRecoveryError': runRecoveryError,
})
