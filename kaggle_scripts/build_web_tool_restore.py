#!/usr/bin/env python3
"""Builds kaggle_scripts/web_tool_restore.py = web_tool_restore.template.py + the gateway source (web_gateway/, tests excluded) embedded as base64 tar.gz.
Run after ANY change to web_gateway/:   python build_web_tool_restore.py"""
import base64, gzip, hashlib, io, pathlib, tarfile
HERE = pathlib.Path(__file__).resolve().parent; SRC = HERE / "web_gateway"
buf = io.BytesIO()
with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=9, mtime=0) as gz, tarfile.open(fileobj=gz, mode="w") as t:
    for f in sorted(SRC.rglob("*")):
        rel = f.relative_to(SRC).as_posix()
        if not f.is_file() or "__pycache__" in rel or rel.startswith("tests/") or rel.endswith((".pyc", ".log")): continue
        data = f.read_bytes().replace(b"\r\n", b"\n"); ti = tarfile.TarInfo(rel); ti.size = len(data); ti.mtime = 0; ti.mode = 0o644
        t.addfile(ti, io.BytesIO(data))
raw = buf.getvalue(); b64 = base64.b64encode(raw).decode()
tpl = (HERE / "web_tool_restore.template.py").read_text(encoding="utf-8")
assert "__PAYLOAD_B64__" in tpl and "__PAYLOAD_SHA256__" in tpl
out = tpl.replace("__PAYLOAD_SHA256__", hashlib.sha256(raw).hexdigest()).replace("__PAYLOAD_B64__", b64)
(HERE / "web_tool_restore.py").write_text(out, encoding="utf-8", newline="\n")
print(f"built web_tool_restore.py: payload {len(raw):,} bytes gz ({len(b64):,} base64), sha256 {hashlib.sha256(raw).hexdigest()[:16]}..., total file {len(out):,} chars")
