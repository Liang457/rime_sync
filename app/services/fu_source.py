"""辅码源（base_fu）：与 rime-ice git 基座并列的第二上游。

服务器内置的固定数据管道：raw 直连魔然上游两个数据文件（**不建 git 仓库**，
不碰 store.rebuild_base）→ 纯函数转换 → zrm_fu.dict.yaml 以 base_fu 来源
落库。转换是确定性的：同输入必同输出，sha3 不变即幂等（add_many unchanged）。

- 数据源：rimeinn/rime-moran main 分支的 components/chars/source/ 下
  moran_chai.txt（拆分数据，settings.base_fu.url 指向它）与 chars.txt
  （字频，按约定取同目录同名文件派生）；
- 版本号取 moran_chai.txt 内 `# Last-Modified-Date:` 注释行（不调 GitHub API）；
- zrm_fu.dict.yaml 留在清单根目录：**不进 cn_dicts/**，与 import_tables
  联动、/api/publish 零交集；
- zrm_fu.schema.yaml 与 double_pinyin.custom.yaml 不归自动更新管；后者只被
  控制台「引导键」卡通过 apply_guide_key 行级改写（保注释）。

只做文本抓取/转换/落库，不执行任何抓取回来的内容。
"""
from __future__ import annotations

import re
import urllib.request

from . import custom_yaml
from .store import AddItem, FileStore, SOURCE_BASE_FU

# 辅码表在清单里的固定位置（根目录，不进 cn_dicts/）
FU_DICT_PATH = "zrm_fu.dict.yaml"
# 引导键设置卡改写的补丁文件与其中两个目标键
GUIDE_KEY_FILE = "double_pinyin.custom.yaml"
GUIDE_KEY_PATCH = "search/key"
GUIDE_ALPHABET_PATCH = "speller/alphabet"

# 字频文件与拆分数据同目录，按文件名派生（换镜像源只需改 url 里的域名/目录）
CHARS_FILE = "chars.txt"
FETCH_TIMEOUT = 60  # 秒；单文件 2MB 上下，给慢网络留余量

# 引导键合法集合之外的禁止项：ASCII 字母数字（与正常输入冲突）、反引号
# （保留在 alphabet 里防误触上屏，不作引导键）、引号/反斜杠（YAML 转义复杂）、
# 空白与空串
_GUIDE_FORBIDDEN = ("`", '"', "'", "\\")


class FuError(RuntimeError):
    """辅码源更新失败（网络/数据/转换）。路由层转 toast，调度层只记 activity。"""


def _chars_url(chai_url: str) -> str:
    """由 moran_chai.txt 的 url 派生同目录 chars.txt 的 url。"""
    dir_url = chai_url.rsplit("/", 1)[0]
    if "/" not in chai_url or dir_url == chai_url:
        raise FuError(f"数据源地址不合法（取不到目录）：{chai_url}")
    return f"{dir_url}/{CHARS_FILE}"


def fetch_url(url: str, timeout: int = FETCH_TIMEOUT) -> str:
    """抓取一个上游数据文件（utf-8 文本）。独立函数便于测试替换。"""
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310
        data = resp.read()
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise FuError(f"上游数据不是 utf-8 文本：{url}") from e


def _is_cjk(ch: str) -> bool:
    o = ord(ch)
    return (o == 0x3007 or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF
            or 0xF900 <= o <= 0xFAFF or 0x20000 <= o <= 0x3FFFF)


def convert(chai_text: str, chars_text: str) -> tuple[str, dict]:
    """把魔然拆分数据转成 zrm_fu.dict.yaml 文本。

    纯函数：输出只取决于两个输入（确定性排序 (-频, 字)、(字,码) 去重、
    CJK 过滤、表头条数注释行、末尾单换行）。返回 (yaml 文本, 统计 dict)，
    统计含 version/rows/chars/bad_code/dup，仅供展示与校验。
    """
    tab = chr(9)
    version = ""
    chai: list[tuple[str, str]] = []
    bad_code = 0
    for line in chai_text.splitlines():
        if line.startswith("# Last-Modified-Date"):
            version = line.split(":", 1)[1].strip()
        if not line or line.startswith("#"):
            continue
        cols = line.split(tab)
        if len(cols) < 3:
            continue
        ch, code = cols[0], cols[1]
        if not re.fullmatch(r"[a-z]{2}", code):
            bad_code += 1
            continue
        chai.append((ch, code))

    freq: dict[str, int] = {}
    for line in chars_text.splitlines():
        if line.startswith("#"):
            continue
        cols = line.split(tab)
        if len(cols) < 4:
            continue
        try:
            trad = int(cols[2] or 0)
            simp = int(cols[3] or 0)
        except ValueError:
            trad = simp = 0
        freq[cols[0]] = max(freq.get(cols[0], 0), simp or trad)

    seen: set[tuple[str, str]] = set()
    pairs: list[tuple[str, str]] = []
    dup = 0
    for ch, code in chai:
        if not _is_cjk(ch):
            continue
        if (ch, code) in seen:
            dup += 1
            continue
        seen.add((ch, code))
        pairs.append((ch, code))

    pairs.sort(key=lambda t: (-freq.get(t[0], 0), t[0]))
    chars_cov = {ch for ch, _ in pairs}

    out = [
        "# zrm_fu.dict.yaml —— 自然码两键辅码表（魔然口径）",
        "# 来源: rimeinn/rime-moran components/chars/source/moran_chai.txt",
        "# 拆分数据版本: " + version,
        "# License: CC BY-NC-SA 4.0 (c) 2024-2026 Project Moran / ksqsf",
        "# 非商业使用；若公开分发本衍生表，须同样以 CC BY-NC-SA 4.0 发布并保留署名",
        "# 转换: 仅保留 字+两键辅码，按简频降序；共 " + str(len(pairs)) + " 条",
        "# encoding: utf-8",
        "---",
        "name: zrm_fu",
        'version: "' + version.replace("-", ".") + '"',
        "sort: by_weight",
        "...",
    ]
    for ch, code in pairs:
        out.append(ch + tab + code)
    text = chr(10).join(out) + chr(10)
    stats = {
        "version": version.replace("-", "."),
        "rows": len(pairs),
        "chars": len(chars_cov),
        "bad_code": bad_code,
        "dup": dup,
    }
    return text, stats


# ---- 引导键（double_pinyin.custom.yaml 行级改写） ----------------------------

# speller/alphabet 固定取值：26 小写 + 26 大写 + 反引号 + 引导键
# （与现网手写值同构：反引号保留防误触上屏，结尾是引导键本身）
GUIDE_ALPHABET = (
    "abcdefghijklmnopqrstuvwxyz" "ABCDEFGHIJKLMNOPQRSTUVWXYZ" "`"
)


def validate_guide_key(raw: str) -> str:
    """引导键校验：恰好一个字符，且不得为 ASCII 字母/数字、反引号/引号/
    反斜杠/空白/空串。合法则原样返回，否则抛 ValueError。"""
    key = (raw or "").strip()
    if len(key) != 1:
        raise ValueError("引导键必须是恰好一个字符")
    if key.isascii() and key.isalnum():
        raise ValueError("引导键不能是英文字母或数字（会与正常输入冲突）")
    if key.isspace() or key in _GUIDE_FORBIDDEN:
        raise ValueError("引导键不能是反引号/引号/反斜杠或空白字符")
    return key


def guide_alphabet_value(key: str) -> str:
    """引导键对应的 speller/alphabet 取值（26 小写 + 26 大写 + ` + 引导键）。"""
    return GUIDE_ALPHABET + key


def apply_guide_key(text: str, key: str) -> str:
    """行级替换 double_pinyin.custom.yaml 的 search/key 与 speller/alphabet
    两个值，文件头与行尾的手写注释原样保留。

    不走 custom_yaml 序列化——safe_dump 会丢掉全部注释；这里只动目标行的
    值部分（值统一带双引号，校验已排除引号/反斜杠，不会破坏 YAML）。
    目标行缺失（文件被手改成别的结构）时抛 ValueError，请回源码模式手改。
    """
    key_re = re.compile(r"(?m)^([ \t]+%s:[ \t]*)" % re.escape(GUIDE_KEY_PATCH)
                        + r"[^\n]*$")
    alphabet_re = re.compile(
        r"(?m)^([ \t]+%s:[ \t]*)" % re.escape(GUIDE_ALPHABET_PATCH) + r"[^\n]*$")
    if not key_re.search(text) or not alphabet_re.search(text):
        raise ValueError(
            f"{GUIDE_KEY_FILE} 里没有 {GUIDE_KEY_PATCH} 或 "
            f"{GUIDE_ALPHABET_PATCH} 配置行，请到「配置管理」源码模式手改")
    text = key_re.sub(lambda m: m.group(1) + f'"{key}"', text)
    return alphabet_re.sub(
        lambda m: m.group(1) + f'"{guide_alphabet_value(key)}"', text)


class FuSource:
    """辅码源管理：抓取 → 转换 → 落库，另读状态供控制台展示。"""

    def __init__(self, store: FileStore, settings):
        self.store = store
        self.settings = settings
        # 抓取注入点：单测不联网，替换本属性为假抓取
        self.fetch = fetch_url

    # ---- 状态（页面 / /api/status 展示） -----------------------------------

    def guide_key(self) -> str:
        """当前引导键：从 double_pinyin.custom.yaml 的 patch 里解析；
        文件不在库或没配则返回空串。"""
        path = self.store.get_path(GUIDE_KEY_FILE)
        if path is None:
            return ""
        try:
            patch = custom_yaml.parse_patch(
                path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError, NotImplementedError):
            return ""
        value = patch.get(GUIDE_KEY_PATCH)
        return value if isinstance(value, str) else ""

    def status(self) -> dict:
        """源 url 与在库文件元数据；调度态由 fu 调度器的 status() 另行提供。"""
        meta = self.store.manifest()["files"].get(FU_DICT_PATH)
        return {
            "url": self.settings.base_fu_url,
            "present": meta is not None,
            "version": (meta or {}).get("version", ""),
            "sha3": (meta or {}).get("sha3", ""),
            "size": (meta or {}).get("size", 0),
            "mtime": (meta or {}).get("mtime", 0),
            "source": (meta or {}).get("source", ""),
            "guide_key": self.guide_key(),
        }

    # ---- 更新 ----------------------------------------------------------------

    def update_now(self, trigger: str = "手动") -> dict:
        """抓取两个上游文件 → 转换 → 入库。

        成功返回 {changed, version, rows, sha3, size, fetched_ok}；任何一步
        失败不落库、抛 FuError（路由层转 toast）。成功与失败都写
        activity("fu-source", ...)，供页面取「上次更新时间与结果」。
        """
        url = self.settings.base_fu_url
        try:
            chai_text = self.fetch(url)
            chars_text = self.fetch(_chars_url(url))
            text, stats = convert(chai_text, chars_text)
            if not stats["version"]:
                raise FuError("上游数据缺少 # Last-Modified-Date 版本注释行，拒绝入库")
            if not stats["rows"]:
                raise FuError("转换结果为空（上游数据不含有效的两键辅码行），拒绝入库")
        except FuError as e:
            self.store.activity("fu-source", f"辅码源更新失败：{e}")
            raise
        except Exception as e:
            self.store.activity("fu-source", f"辅码源更新失败：{e}")
            raise FuError(f"辅码源更新失败：{e}") from e

        results = self.store.add_many(
            [AddItem(FU_DICT_PATH, text.encode("utf-8"),
                     source=SOURCE_BASE_FU, version=stats["version"])],
            detail=(f"辅码源更新 {FU_DICT_PATH}（{stats['version']}，"
                    f"{stats['rows']} 条）"),
        )
        r = results[0]
        changed = r["status"] != "unchanged"
        tail = "" if changed else "，内容无变化"
        self.store.activity(
            "fu-source",
            f"{trigger}更新辅码源：{stats['version']}，{stats['rows']} 条{tail}",
        )
        return {"changed": changed, "version": stats["version"],
                "rows": stats["rows"], "sha3": r["sha3"], "size": r["size"],
                "fetched_ok": True}

    def run_scheduled(self) -> dict:
        """调度器到点入口：update_now 的失败兜底包装（失败不抛，转结果 dict）。

        update_now 自身已把成功/失败写进 activity，这里不再重复记录。
        """
        try:
            r = self.update_now(trigger="自动")
        except FuError as e:
            return {"ok": False, "detail": f"自动更新辅码源失败：{e}"}
        tail = "，内容无变化" if not r["changed"] else ""
        return {"ok": True,
                "detail": f"自动更新辅码源：{r['version']}，{r['rows']} 条{tail}"}
