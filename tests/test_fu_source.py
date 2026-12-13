"""辅码源（base_fu）：纯函数转换、抓取落库、调度、引导键、控制台路由。

单测不联网：FuSource.fetch 一律替换为假抓取。
"""
import hashlib
import json
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from app.services import fu_source as fu_mod
from app.services.fu_source import (
    GUIDE_ALPHABET,
    GUIDE_KEY_FILE,
    FuError,
    apply_guide_key,
    convert,
    validate_guide_key,
)

# /tmp/zrm-fu-ctx/ 是 2026-12-13 现场验证用的 fixture（金标输出与现网 store
# 文件逐字节一致）；临时目录可能被清掉，存在时才跑金标比对。
FIXTURE_DIR = Path("/tmp/zrm-fu-ctx")
GOLDEN_SHA3 = "d0aef349"

TAB = chr(9)

# 迷你合成数据：覆盖版本行提取、注释/空行跳过、非两键码剔除、CJK 过滤、
# (字,码) 去重、频序排序（Python 稳定排序保持同键插入序）
CHAI = (
    "# Last-Modified-Date: 2026-11-24\n"
    "# 注释行应被跳过\n"
    f"字{TAB}ab{TAB}sp1\n"
    f"字{TAB}ab{TAB}sp2\n"          # (字,ab) 完全重复 → 去重
    f"字{TAB}cd{TAB}sp3\n"
    f"中{TAB}ab{TAB}sp4\n"
    "\n"                             # 空行跳过
    f"外{TAB}AX{TAB}sp5\n"          # 非两键小写码 → 剔除并计数
    f"A{TAB}ab{TAB}sp6\n"           # 非 CJK 字 → 过滤
    f"日{TAB}ai{TAB}sp7\n"
    f"丂{TAB}zz{TAB}sp8\n"          # 生僻字（频次 0）垫底
)
CHARS = (
    "# 注释行应被跳过\n"
    f"中{TAB}zh{TAB}10{TAB}300\n"
    f"字{TAB}zi{TAB}5{TAB}0\n"      # 简频 0 → 回落繁频 5
    f"日{TAB}ri{TAB}8{TAB}80\n"
)
EXPECTED = (
    "# zrm_fu.dict.yaml —— 自然码两键辅码表（魔然口径）\n"
    "# 来源: rimeinn/rime-moran components/chars/source/moran_chai.txt\n"
    "# 拆分数据版本: 2026-11-24\n"
    "# License: CC BY-NC-SA 4.0 (c) 2024-2026 Project Moran / ksqsf\n"
    "# 非商业使用；若公开分发本衍生表，须同样以 CC BY-NC-SA 4.0 发布并保留署名\n"
    "# 转换: 仅保留 字+两键辅码，按简频降序；共 5 条\n"
    "# encoding: utf-8\n"
    "---\n"
    "name: zrm_fu\n"
    'version: "2026.11.24"\n'
    "sort: by_weight\n"
    "...\n"
    f"中{TAB}ab\n"
    f"日{TAB}ai\n"
    f"字{TAB}ab\n"
    f"字{TAB}cd\n"
    f"丂{TAB}zz\n"
)


def toast_of(resp) -> str:
    return urllib.parse.unquote(resp.headers.get("X-Toast-Data", ""))


def fake_fetch_factory():
    """按 url 里出现的数据文件名分发迷你合成数据；记录调用过的 url。"""
    calls: list[str] = []

    def fetch(url, timeout=60):
        calls.append(url)
        return CHAI if "moran_chai" in url else CHARS

    fetch.calls = calls
    return fetch


# ---- 纯函数 convert ----------------------------------------------------------


def test_convert_synthetic_exact_bytes():
    text, stats = convert(CHAI, CHARS)
    assert text == EXPECTED                       # 逐字节（含末尾单换行）
    assert stats["version"] == "2026.11.24"       # 日期横线 → 点分
    assert stats["rows"] == 5
    assert stats["chars"] == 4                    # 中/日/字/丂
    assert stats["bad_code"] == 1                 # 外 AX
    assert stats["dup"] == 1                      # (字,ab)
    assert hashlib.sha3_256(text.encode("utf-8")).hexdigest() == \
        hashlib.sha3_256(EXPECTED.encode("utf-8")).hexdigest()


def test_convert_deterministic():
    assert convert(CHAI, CHARS) == convert(CHAI, CHARS)


def test_convert_matches_golden_fixture():
    """金标比对：/tmp/zrm-fu-ctx 现场验证件（sha3-256 前缀 d0aef349）。"""
    chai = FIXTURE_DIR / "moran_chai.txt"
    chars = FIXTURE_DIR / "chars.txt"
    golden = FIXTURE_DIR / "zrm_fu.dict.yaml"
    if not (chai.exists() and chars.exists() and golden.exists()):
        pytest.skip("/tmp/zrm-fu-ctx fixture 不在场")
    text, _ = convert(chai.read_text("utf-8"), chars.read_text("utf-8"))
    assert text == golden.read_text("utf-8")
    assert hashlib.sha3_256(text.encode("utf-8")).hexdigest().startswith(GOLDEN_SHA3)


def test_convert_without_version_line():
    chai = CHAI.replace("# Last-Modified-Date: 2026-11-24\n", "")
    text, stats = convert(chai, CHARS)
    assert stats["version"] == ""
    assert 'version: ""' in text


def test_chars_url_derived_from_chai_url():
    url = "https://raw.githubusercontent.com/rimeinn/rime-moran/main" \
          "/components/chars/source/moran_chai.txt"
    assert fu_mod._chars_url(url).endswith("/components/chars/source/chars.txt")


# ---- FuSource.update_now ------------------------------------------------------


def _install_fake_fetch(app, monkeypatch):
    fu = app.extensions["fu_source"]
    fake = fake_fetch_factory()
    monkeypatch.setattr(fu, "fetch", fake)
    return fu, fake


def test_update_now_happy_path(env, monkeypatch):
    app, client, root = env
    fu, fake = _install_fake_fetch(app, monkeypatch)
    r = fu.update_now()
    assert r["changed"] is True and r["fetched_ok"] is True
    assert r["version"] == "2026.11.24" and r["rows"] == 5
    assert r["size"] > 0 and r["sha3"].startswith("sha3-256:")
    assert len(fake.calls) == 2                    # moran_chai.txt + chars.txt
    manifest = json.loads((root / "store" / "manifest.json").read_text("utf-8"))
    meta = manifest["files"]["zrm_fu.dict.yaml"]
    assert meta["source"] == "base_fu" and meta["version"] == "2026.11.24"
    # 文件落盘在根目录，不进 cn_dicts/
    assert (root / "store" / "files" / "zrm_fu.dict.yaml").is_file()
    activities = json.loads((root / "store" / "activity.json").read_text("utf-8"))
    assert any(a["kind"] == "fu-source" and "更新辅码源" in a["detail"]
               for a in activities)


def test_update_now_takes_over_upload(env, monkeypatch):
    """现网 upload 来源的散件被首次更新自动接管为 base_fu（预期迁移行为）。"""
    app, client, root = env
    from app.services.store import AddItem

    store = app.extensions["store"]
    store.add_many([AddItem("zrm_fu.dict.yaml", b"old upload data",
                            source="upload", version="")])
    fu, _ = _install_fake_fetch(app, monkeypatch)
    r = fu.update_now()
    assert r["changed"] is True
    manifest = json.loads((root / "store" / "manifest.json").read_text("utf-8"))
    assert manifest["files"]["zrm_fu.dict.yaml"]["source"] == "base_fu"


def test_update_now_idempotent(env, monkeypatch):
    app, client, root = env
    fu, _ = _install_fake_fetch(app, monkeypatch)
    r1 = fu.update_now()
    r2 = fu.update_now()
    assert r1["changed"] is True and r2["changed"] is False
    assert r1["sha3"] == r2["sha3"]


def test_update_now_fetch_failure_no_write(env, monkeypatch):
    """抓取失败：不落库、抛 FuError、activity 记录失败。"""
    app, client, root = env
    store = app.extensions["store"]
    fu = app.extensions["fu_source"]

    def boom(url, timeout=60):
        raise urllib.error.URLError("断网")

    monkeypatch.setattr(fu, "fetch", boom)
    with pytest.raises(FuError):
        fu.update_now()
    assert "zrm_fu.dict.yaml" not in store.manifest()["files"]
    activities = json.loads((root / "store" / "activity.json").read_text("utf-8"))
    assert any(a["kind"] == "fu-source" and "失败" in a["detail"]
               for a in activities)


def test_update_now_rejects_data_without_version(env, monkeypatch):
    """上游数据缺 # Last-Modified-Date → 拒绝入库（不落库）。"""
    app, client, root = env
    store = app.extensions["store"]
    fu = app.extensions["fu_source"]
    monkeypatch.setattr(fu, "fetch",
                        lambda url, timeout=60: CHAI.replace(
                            "# Last-Modified-Date: 2026-11-24\n", ""))
    with pytest.raises(FuError):
        fu.update_now()
    assert "zrm_fu.dict.yaml" not in store.manifest()["files"]


def test_status_and_guide_key_default(env):
    app, client, root = env
    fu = app.extensions["fu_source"]
    st = fu.status()
    assert st["present"] is False and st["guide_key"] == ""
    assert st["url"].endswith("moran_chai.txt")


# ---- 引导键 ---------------------------------------------------------------------


def test_validate_guide_key():
    assert validate_guide_key(";") == ";"
    assert validate_guide_key(" / ") == "/"       # 首尾空白剥离
    for bad in ("", "a", "Z", "1", ";;", "`", '"', "\\", " ", "\t"):
        with pytest.raises(ValueError):
            validate_guide_key(bad)


def test_apply_guide_key_preserves_comments():
    # 与现网 double_pinyin.custom.yaml 同构（手写头注释 + 行尾注释）
    text = (
        "# 自然码两键辅码（魔然口径）—— db 反查，单引导键 /\n"
        "# search.lua 的引导键是全局共享配置，只能有一把。\n"
        "patch:\n"
        "  schema/dependencies: [melt_eng, radical_pinyin, zrm_fu]  # 挂进依赖链\n"
        "  key_binder/search: null                # 释放全局引导键（原值 `）\n"
        "  speller/alphabet: zyxwvutsrqponmlkjihgfedcbaZYXWVUTSRQPONMLKJIHGFEDCBA`/\n"
        "  engine/filters:\n"
        "    - lua_filter@*search                        # 自然码两键辅码（db 反查）\n"
        "  search/schema: false     # 关 schema 反查\n"
        "  search/db: [zrm_fu]\n"
        '  search/key: "/"\n'
    )
    new = apply_guide_key(text, ";")
    assert '# 自然码两键辅码（魔然口径）' in new          # 头注释保留
    assert "# 挂进依赖链" in new                        # 行尾注释保留
    assert '  search/key: ";"' in new
    assert f'  speller/alphabet: "{GUIDE_ALPHABET};"' in new   # 字母表 + 新引导键
    assert "engine/filters" in new                      # 其余内容原样
    # 幂等：同键再改一次不变
    assert apply_guide_key(new, ";") == new


def test_apply_guide_key_rejects_missing_lines():
    with pytest.raises(ValueError):
        apply_guide_key("patch:\n  other: 1\n", ";")


def test_guide_key_route(env):
    app, client, root = env
    from app.services.store import AddItem

    store = app.extensions["store"]
    store.add_many([AddItem(
        GUIDE_KEY_FILE,
        b"# hand written header\npatch:\n"
        b"  speller/alphabet: abcXYZ`/\n  search/key: \"/\"\n"
        b"  schema/dependencies: [zrm_fu]  # keep me\n",
        source="upload")])
    r = client.post("/base/fu/key", data={"key": ";"})
    assert "引导键已设为 ;" in toast_of(r)
    assert "fuUpdated" in r.headers["HX-Trigger"]
    text = (root / "store" / "files" / GUIDE_KEY_FILE).read_text("utf-8")
    assert "# hand written header" in text and "# keep me" in text
    assert 'search/key: ";"' in text
    manifest = json.loads((root / "store" / "manifest.json").read_text("utf-8"))
    assert manifest["files"][GUIDE_KEY_FILE]["source"] == "console"
    # 状态卡回显当前引导键
    fu = app.extensions["fu_source"]
    assert fu.guide_key() == ";"
    page = client.get("/base")
    assert "当前引导键" in page.get_data(as_text=True)


def test_guide_key_route_rejects_invalid(env):
    app, client, root = env
    for bad in ("a", "1", "", "`", '"', "//"):
        r = client.post("/base/fu/key", data={"key": bad})
        assert "引导键" in toast_of(r)
    # 文件不在库
    r = client.post("/base/fu/key", data={"key": ";"})
    assert "文件库里没有" in toast_of(r)


def test_guide_key_route_missing_config_lines(env):
    app, client, root = env
    from app.services.store import AddItem

    store = app.extensions["store"]
    store.add_many([AddItem(GUIDE_KEY_FILE, b"patch:\n  other: 1\n",
                            source="console")])
    r = client.post("/base/fu/key", data={"key": ";"})
    assert "源码模式" in toast_of(r)


# ---- 调度（fu 侧注入点） ---------------------------------------------------------


def test_fu_scheduler_fires_and_records(env, monkeypatch):
    app, client, root = env
    settings = app.extensions["settings"]
    fu, _ = _install_fake_fetch(app, monkeypatch)
    sched = app.extensions["fu_scheduler"]
    settings.set_base_fu_schedule(True, "* * * * *")
    sched.reconfigure()
    assert sched.check_once(3600.0) is None            # 只排期（下一整分）
    r = sched.check_once(3660.0)
    assert r and r["ok"] and "自动更新辅码源" in r["detail"]
    assert sched.status()["last"]["ok"] is True
    activities = json.loads((root / "store" / "activity.json").read_text("utf-8"))
    assert any(a["kind"] == "fu-source" for a in activities)


def test_fu_scheduler_failure_not_raised(env, monkeypatch):
    app, client, root = env
    settings = app.extensions["settings"]
    fu = app.extensions["fu_source"]

    def boom(url, timeout=60):
        raise urllib.error.URLError("断网")

    monkeypatch.setattr(fu, "fetch", boom)
    settings.set_base_fu_schedule(True, "* * * * *")
    sched = app.extensions["fu_scheduler"]
    sched.reconfigure()
    sched.check_once(3600.0)
    r = sched.check_once(3660.0)
    assert r and r["ok"] is False and "失败" in r["detail"]
    assert sched.status()["last"]["ok"] is False


# ---- 控制台路由与页面 -------------------------------------------------------------


def test_fu_update_route(env, monkeypatch):
    app, client, root = env
    _install_fake_fetch(app, monkeypatch)
    r = client.post("/base/fu/update", data={})
    assert "辅码源更新完成" in toast_of(r)
    assert "fuUpdated" in r.headers["HX-Trigger"]
    manifest = json.loads((root / "store" / "manifest.json").read_text("utf-8"))
    assert manifest["files"]["zrm_fu.dict.yaml"]["source"] == "base_fu"


def test_fu_update_route_failure(env, monkeypatch):
    app, client, root = env
    fu = app.extensions["fu_source"]
    monkeypatch.setattr(fu, "fetch",
                        lambda url, timeout=60: (_ for _ in ()).throw(
                            urllib.error.URLError("断网")))
    r = client.post("/base/fu/update", data={})
    assert "辅码源更新失败" in toast_of(r)


def test_fu_schedule_route(env):
    app, client, root = env
    settings = app.extensions["settings"]
    r = client.post("/base/fu/schedule", data={"enabled": "on", "cron": "bad!"})
    assert "无效" in toast_of(r)
    assert settings.base_fu_auto_update is False
    r = client.post("/base/fu/schedule",
                    data={"enabled": "on", "cron": "30 5 * * *"})
    assert "已开启" in toast_of(r)
    assert settings.base_fu_auto_update is True
    assert settings.base_fu_cron == "30 5 * * *"
    assert app.extensions["fu_scheduler"].status()["enabled"] is True
    cfg = json.loads((root / "config" / "server.json").read_text("utf-8"))
    assert cfg["base_fu"]["cron"] == "30 5 * * *"
    r = client.post("/base/fu/schedule", data={})
    assert "已关闭" in toast_of(r)
    assert settings.base_fu_auto_update is False


def test_fu_status_partial_refresh(env, monkeypatch):
    app, client, root = env
    _install_fake_fetch(app, monkeypatch)
    client.post("/base/fu/update", data={})
    html = client.get("/base/fu/status").get_data(as_text=True)
    assert "base_fu" in html and "2026.11.24" in html
    assert "zrm_fu.dict.yaml" in html                  # 辅码源文件表


def test_base_page_has_fu_zone_and_pages_split(env, monkeypatch):
    """基座页双区；词库文件页把 base_fu 与 base 同等排除。"""
    app, client, root = env
    _install_fake_fetch(app, monkeypatch)
    client.post("/base/fu/update", data={})
    page = client.get("/base").get_data(as_text=True)
    assert "辅码源 · 自然码两键辅码" in page
    assert "zrm_fu.dict.yaml" in page
    files_page = client.get("/files").get_data(as_text=True)
    assert "zrm_fu.dict.yaml" not in files_page
    # 来源下拉也不提供 base_fu
    assert 'value="base_fu"' not in files_page


def test_api_status_base_fu(env, monkeypatch):
    app, client, root = env
    s = client.get("/api/status").get_json()
    assert s["server_version"] == "2.2.0"
    assert s["base_fu"]["present"] is False
    assert s["base_fu"]["url"].endswith("moran_chai.txt")
    _install_fake_fetch(app, monkeypatch)
    client.post("/base/fu/update", data={})
    s = client.get("/api/status").get_json()
    assert s["base_fu"]["present"] is True
    assert s["base_fu"]["version"] == "2026.11.24"
    assert s["base_fu"]["source"] == "base_fu"


def test_settings_base_fu_url_validation(env):
    app, client, root = env
    settings = app.extensions["settings"]
    with pytest.raises(ValueError):
        settings.set_base_fu_url("ftp://example/x.txt")
    settings.set_base_fu_url("https://mirror.example.com/moran/moran_chai.txt")
    assert settings.base_fu_url == "https://mirror.example.com/moran/moran_chai.txt"
    cfg = json.loads((root / "config" / "server.json").read_text("utf-8"))
    assert cfg["base_fu"]["url"].endswith("moran_chai.txt")
