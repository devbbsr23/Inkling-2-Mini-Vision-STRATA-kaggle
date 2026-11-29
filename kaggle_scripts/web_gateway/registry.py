"""Modular tool registry + strict argument validation. To add a tool: create a module in tools/ and decorate a function with @register(...).
The gateway auto-loads every module in tools/ at start; nothing else needs to change."""
import importlib, pkgutil, json, os

REGISTRY = {}

class Tool:
    def __init__(self, name, description, parameters, handler, timeout, untrusted, enabled_by_default):
        self.name, self.description, self.parameters, self.handler = name, description, parameters, handler
        self.timeout, self.untrusted, self.default = timeout, untrusted, enabled_by_default
    def openai(self):
        return {"type": "function", "function": {"name": self.name, "description": self.description, "parameters": self.parameters}}

def register(name, description, parameters, timeout=30, untrusted=True, enabled=True):
    """handler signature: handler(ctx, args) -> dict   (args already validated; ctx has .rid .cfg .browser .log)"""
    def deco(fn):
        REGISTRY[name] = Tool(name, description, parameters, fn, timeout, untrusted, enabled); return fn
    return deco

def autoload(pkg="tools"):
    mod = importlib.import_module(pkg)
    for m in pkgutil.iter_modules(mod.__path__): importlib.import_module(f"{pkg}.{m.name}")
    return sorted(REGISTRY)

def enabled_tools(cfg):
    names = cfg.get("enabled_tools")
    return [t for n, t in REGISTRY.items() if (n in names if names else t.default)]

# ------------------------------------------------------------------ validation (JSON-schema subset, strict) ---------------------------
def _coerce(v, typ):
    if typ == "integer":
        if isinstance(v, bool): raise ValueError("expected integer")
        if isinstance(v, int): return v
        if isinstance(v, float) and v.is_integer(): return int(v)
        if isinstance(v, str) and v.strip().lstrip("-").isdigit(): return int(v)
        raise ValueError("expected integer")
    if typ == "number":
        if isinstance(v, bool): raise ValueError("expected number")
        if isinstance(v, (int, float)): return v
        if isinstance(v, str):
            try: return float(v)
            except ValueError: pass
        raise ValueError("expected number")
    if typ == "boolean":
        if isinstance(v, bool): return v
        if isinstance(v, str) and v.lower() in ("true", "false"): return v.lower() == "true"
        raise ValueError("expected boolean")
    if typ == "string":
        if isinstance(v, str): return v
        raise ValueError("expected string")
    if typ == "array":
        if isinstance(v, list): return v
        raise ValueError("expected array")
    raise ValueError(f"unsupported type {typ}")

def validate_args(schema, args):
    """Returns (clean_args, errors). Unknown arguments are rejected; defaults are applied; strings/numbers are coerced leniently."""
    errors, clean = [], {}
    if not isinstance(args, dict): return {}, ["arguments must be a JSON object"]
    props = schema.get("properties", {})
    for k in args:
        if k not in props: errors.append(f"unknown argument '{k}' (allowed: {sorted(props)})")
    for k, spec in props.items():
        if k not in args or args[k] is None:
            if k in schema.get("required", []): errors.append(f"missing required argument '{k}'")
            elif "default" in spec: clean[k] = spec["default"]
            continue
        try: v = _coerce(args[k], spec.get("type", "string"))
        except ValueError as e: errors.append(f"argument '{k}': {e}"); continue
        if "enum" in spec and v not in spec["enum"]: errors.append(f"argument '{k}' must be one of {spec['enum']}"); continue
        if isinstance(v, str):
            if len(v) > spec.get("maxLength", 4096): errors.append(f"argument '{k}' is too long"); continue
            if len(v) < spec.get("minLength", 0): errors.append(f"argument '{k}' is too short"); continue
        if isinstance(v, (int, float)):
            if "minimum" in spec and v < spec["minimum"]: v = spec["minimum"]        # clamp instead of failing: models often over-ask
            if "maximum" in spec and v > spec["maximum"]: v = spec["maximum"]
        clean[k] = v
    return clean, errors
