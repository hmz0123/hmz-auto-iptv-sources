import json
import os
import tempfile


TVBOX_FIELDS = {
    "updated_at", "spider", "wallpaper", "lives", "sites", "parses",
    "flags", "ijk", "ads",
}


def validate_artifact(kind, value):
    if kind == "tvbox":
        if not isinstance(value, dict) or not TVBOX_FIELDS.issubset(value):
            raise ValueError("TVBox config is missing required fields")
        if not isinstance(value["sites"], list) or not isinstance(value["lives"], list):
            raise ValueError("TVBox sites and lives must be lists")
        site_fields = {"key", "name", "type", "api"}
        live_fields = {"name", "type", "url", "playerType", "ua", "epg", "logo"}
        if not all(isinstance(item, dict) and site_fields.issubset(item) for item in value["sites"]):
            raise ValueError("TVBox sites are missing required client fields")
        if not all(isinstance(item, dict) and live_fields.issubset(item) for item in value["lives"]):
            raise ValueError("TVBox live entries are missing required client fields")
        if not all(isinstance(value[key], list) for key in ("parses", "flags", "ijk", "ads")):
            raise ValueError("TVBox collection fields must be lists")
    elif kind == "home":
        required = {"code", "msg", "page", "pagecount", "limit", "total", "home_source_url", "list"}
        if not isinstance(value, dict) or not required.issubset(value) or not isinstance(value["list"], list):
            raise ValueError("home feed has an invalid shape")
    elif kind == "token_template":
        required = {
            "_说明", "ali_token", "quark_cookie", "uc_cookie", "115_cookie",
            "tianyi_cookie", "baidu_cookie", "thread", "chunk_size", "danmu",
        }
        if not isinstance(value, dict) or not required.issubset(value):
            raise ValueError("token template is missing client fields")
        if not isinstance(value["_说明"], list) or not all(
            isinstance(value[key], str)
            for key in ("ali_token", "quark_cookie", "uc_cookie", "115_cookie", "tianyi_cookie", "baidu_cookie")
        ):
            raise ValueError("token template text fields have an invalid shape")
        if (
            not isinstance(value["thread"], int)
            or isinstance(value["thread"], bool)
            or not isinstance(value["chunk_size"], int)
            or isinstance(value["chunk_size"], bool)
            or not isinstance(value["danmu"], bool)
        ):
            raise ValueError("token template options have an invalid shape")
    elif kind == "dc":
        if not isinstance(value, dict) or not isinstance(value.get("urls"), list):
            raise ValueError("dc config must contain a urls list")
        if not all(isinstance(item, dict) and {"url", "name"}.issubset(item) for item in value["urls"]):
            raise ValueError("dc entries must contain url and name")
    elif kind in ("proxy", "registry"):
        if kind == "proxy":
            if not isinstance(value, list):
                raise ValueError("proxy pool must be a list")
            required = {"prefix", "url", "lite_url", "pan_url", "latency", "speed_kbs", "verified", "fail_streak"}
            if not all(isinstance(item, dict) and required.issubset(item) for item in value):
                raise ValueError("proxy records are missing required fields")
        elif not isinstance(value, dict) or not all(
            isinstance(value.get(key), list) for key in ("live_sources", "vod_sources", "cms_apis")
        ):
            raise ValueError("source registry has an invalid shape")
        elif any(
            key in value and not isinstance(value[key], list)
            for key in ("retired_sources", "provider_health_history")
        ):
            raise ValueError("来源注册表的历史字段必须是列表")
    elif kind == "live":
        if not isinstance(value, str) or any(
            line and "," not in line for line in value.splitlines()
        ):
            raise ValueError("live playlist has an invalid row")
    else:
        raise ValueError("unknown artifact type: {}".format(kind))


def _render(path, value, kind):
    validate_artifact(kind, value)
    if kind == "live":
        return value.encode("utf-8")
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def atomic_write_batch(entries):
    """Validate and stage every artifact before replacing any destination."""
    rendered = [(os.fspath(path), _render(path, value, kind)) for path, value, kind in entries]
    staged = []
    backups = {}
    replaced = []
    try:
        for path, data in rendered:
            parent = os.path.dirname(os.path.abspath(path))
            os.makedirs(parent, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix=".artifact-", dir=parent)
            staged.append((path, temp_path))
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if os.path.exists(path):
                with open(path, "rb") as stream:
                    backups[path] = stream.read()
            else:
                backups[path] = None

        for path, temp_path in staged:
            os.replace(temp_path, path)
            replaced.append(path)
    except Exception:
        for path in reversed(replaced):
            previous = backups[path]
            if previous is None:
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
            else:
                with open(path, "wb") as stream:
                    stream.write(previous)
        raise
    finally:
        for _, temp_path in staged:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass


def atomic_write_json(path, value, kind):
    atomic_write_batch([(path, value, kind)])


def atomic_write_text(path, value, kind):
    atomic_write_batch([(path, value, kind)])
