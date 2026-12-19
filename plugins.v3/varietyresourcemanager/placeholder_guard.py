"""占位刮削保护：VRM 插件内对 MP 刮削链的局部 wrapper。

MP 下载整理后立即刮削时 TMDB 可能还没有标题/图片，会生成占位 NFO。
本模块给 NFO 写入 ``<mp_scrape_placeholder>true|false</mp_scrape_placeholder>``
标记，并在 VRM 插件生命周期内 monkeypatch ``ScrapingChain``：

* 已有占位 NFO：允许覆盖（即使策略为仅补缺 / overwrite=False）；
* 已有非占位 NFO：无论策略如何都拒绝覆盖；
* 单集图片刮削：根据同 stem NFO 是否占位，临时覆盖 ``_should_scrape`` 结果。

不修改 MP 核心文件；插件停止时还原原始方法。
"""
from __future__ import annotations

import re
import threading
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Optional

try:  # 测试/宿主 stub 环境兜底
    from app.sdk.logging import logger
except Exception:  # pragma: no cover - 仅测试直接 import 模块时触发
    import logging

    logger = logging.getLogger("varietyresourcemanager.placeholder_guard")

PLACEHOLDER_TAG = "mp_scrape_placeholder"
PLACEHOLDER_OPEN = f"<{PLACEHOLDER_TAG}>"
PLACEHOLDER_CLOSE = f"</{PLACEHOLDER_TAG}>"
_WRAPPER_FLAG = "_vrm_placeholder_guard_wrapper"
_OWNER_TOKEN = object()
_INSTALL_LOCK = threading.RLock()

_ATTR_NFO = "_vrm_guard_orig_scrape_nfo_generic"
_ATTR_SHOULD = "_vrm_guard_orig_should_scrape"
_ATTR_IMAGES = "_vrm_guard_orig_scrape_images_generic"
_ATTR_SHOULD_STATIC = "_vrm_guard_should_is_static"

_PLACEHOLDER_TITLE_RE = re.compile(
    r"^(?:第\s*\d+\s*集|Episode\s*\d+)$", re.IGNORECASE)
_TAG_BLOCK_RE = re.compile(
    rf"[ \t]*<{PLACEHOLDER_TAG}\s*/>[ \t]*(?:\r?\n)?"
    rf"|[ \t]*<{PLACEHOLDER_TAG}\s*>[^<]*</{PLACEHOLDER_TAG}>[ \t]*(?:\r?\n)?"
)
_PROTECTED_SPAN_RE = re.compile(
    r"<!\[CDATA\[.*?\]\]>|<!--.*?-->", re.DOTALL)


# ---------------------------------------------------------------------------
# 纯函数：NFO 占位判定与标记
# ---------------------------------------------------------------------------
def _local_name(tag: Any) -> str:
    if not isinstance(tag, str):
        return ""
    if tag.startswith("{") and "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _parse_root(content: str) -> Optional[ET.Element]:
    if not isinstance(content, str):
        return None
    text = content.lstrip("\ufeff").strip()
    if not text:
        return None
    try:
        return ET.fromstring(text)
    except Exception:
        return None


def _child_text(root: ET.Element, name: str) -> str:
    for child in list(root):
        if _local_name(child.tag).lower() == name.lower():
            return (child.text or "").strip()
    return ""


def _has_tmdb_identity(root: ET.Element) -> bool:
    if _child_text(root, "tmdbid"):
        return True
    for child in list(root):
        if _local_name(child.tag).lower() != "uniqueid":
            continue
        uid_type = str(child.attrib.get("type") or "").strip().lower()
        if uid_type == "tmdb" and (child.text or "").strip():
            return True
    return False


def is_placeholder_nfo(content: str) -> bool:
    """判断 NFO 是否为占位内容；解析失败按非占位保守处理。"""
    root = _parse_root(content)
    if root is None:
        return False

    # 1) 显式标记优先
    marker_text = _child_text(root, PLACEHOLDER_TAG).lower()
    if marker_text in ("true", "1"):
        return True
    if marker_text in ("false", "0"):
        return False

    # 2) lockdata=true 受保护，优先于启发式
    lockdata = _child_text(root, "lockdata").lower()
    if lockdata in ("true", "1"):
        return False

    root_name = _local_name(root.tag).lower()
    title = _child_text(root, "title")
    has_tmdb = _has_tmdb_identity(root)

    if root_name == "episodedetails":
        if not title:
            return True
        if _PLACEHOLDER_TITLE_RE.match(title):
            return True
        if not has_tmdb:
            return True
        return False
    if root_name in ("movie", "tvshow"):
        if not title:
            return True
        if not has_tmdb:
            return True
        return False
    if root_name == "season":
        return not title
    return False


def _protected_spans(text: str) -> list[tuple[int, int]]:
    return [m.span() for m in _PROTECTED_SPAN_RE.finditer(text)]


def _inside_spans(pos: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= pos < end for start, end in spans)


def _strip_marker_blocks(content: str) -> str:
    """移除已有占位标记（跳过 CDATA/注释内部文本）。"""
    spans = _protected_spans(content)
    parts: list[str] = []
    last = 0
    for match in _TAG_BLOCK_RE.finditer(content):
        if _inside_spans(match.start(), spans):
            continue
        parts.append(content[last:match.start()])
        last = match.end()
    parts.append(content[last:])
    return "".join(parts)


def _find_root_close(cleaned: str, root_name: str) -> Optional[int]:
    if not root_name:
        return None
    pattern = re.compile(
        rf"</\s*(?:[A-Za-z_][\w.-]*:)?\s*{re.escape(root_name)}\s*>")
    spans = _protected_spans(cleaned)
    matches = [m for m in pattern.finditer(cleaned)
               if not _inside_spans(m.start(), spans)]
    if not matches:
        return None
    return matches[-1].start()


def mark_nfo(content: str) -> str:
    """插入/更新占位标记，保留 BOM、XML 声明、CDATA 与标签顺序。"""
    if not isinstance(content, str) or not content:
        return content
    cleaned = _strip_marker_blocks(content)
    root = _parse_root(cleaned)
    if root is None:
        return content

    placeholder = is_placeholder_nfo(cleaned)
    tag = f"{PLACEHOLDER_OPEN}{'true' if placeholder else 'false'}{PLACEHOLDER_CLOSE}"
    close_index = _find_root_close(cleaned, _local_name(root.tag))
    if close_index is None:
        return content

    prefix = cleaned[:close_index]
    newline = "\r\n" if "\r\n" in prefix else "\n"
    if prefix.endswith("\n"):
        insertion = f"  {tag}{newline}"
    else:
        insertion = f"{newline}  {tag}{newline}"
    return prefix + insertion + cleaned[close_index:]


def should_write_nfo(existing_exists: bool, existing_placeholder: bool,
                     is_skip: bool) -> bool:
    """NFO 是否允许写入：skip 拒绝；缺失允许；占位允许；非占位拒绝。"""
    if is_skip:
        return False
    if not existing_exists:
        return True
    return bool(existing_placeholder)


# ---------------------------------------------------------------------------
# 读取现有 NFO
# ---------------------------------------------------------------------------
def _read_existing_nfo(chain: Any, base_item: Any, nfo_path: Path,
                       file_item: Any) -> Optional[str]:
    storage_name = (getattr(base_item, "storage", None)
                    or getattr(file_item, "storage", None) or "local")
    if storage_name == "local":
        try:
            return Path(nfo_path).read_text(encoding="utf-8", errors="replace")
        except Exception as err:  # noqa: BLE001
            logger.warning(f"占位刮削保护：读取现有 NFO 失败 {nfo_path} - {err}")
            return None

    downloaded = None
    try:
        downloaded = chain.storagechain.download_file(file_item)
        if downloaded:
            return Path(downloaded).read_text(
                encoding="utf-8", errors="replace")
        logger.warning(f"占位刮削保护：下载现有 NFO 返回空 {nfo_path}")
    except Exception as err:  # noqa: BLE001
        logger.warning(f"占位刮削保护：下载现有 NFO 失败 {nfo_path} - {err}")
    finally:
        if downloaded:
            try:
                downloaded_path = Path(downloaded)
                if downloaded_path.exists() and downloaded_path.resolve() != Path(nfo_path).resolve():
                    downloaded_path.unlink()
            except Exception:  # noqa: BLE001
                pass
    return None


# ---------------------------------------------------------------------------
# Wrapper 工厂
# ---------------------------------------------------------------------------
def _mark_wrapper(fn: Any, owner: Any) -> Any:
    setattr(fn, _WRAPPER_FLAG, True)
    setattr(fn, "_vrm_placeholder_guard_owner", owner)
    return fn


def _make_nfo_wrapper(original: Any, chain_cls: Any, meta_nfo: Any) -> Any:
    def _scrape_nfo_generic(
        self,
        current_fileitem,
        meta,
        mediainfo,
        item_type,
        parent_fileitem=None,
        overwrite: bool = False,
        season_number=None,
        episode_number=None,
    ) -> None:
        def _call_original():
            return original(
                self, current_fileitem, meta, mediainfo, item_type,
                parent_fileitem=parent_fileitem, overwrite=overwrite,
                season_number=season_number, episode_number=episode_number)

        try:
            nfo_option = self.scraping_policies.option(item_type, meta_nfo)
            if getattr(nfo_option, "is_skip", False):
                return _call_original()

            base_item, nfo_path = self._get_target_fileitem_and_path(
                current_fileitem=current_fileitem,
                item_type=item_type,
                metadata_type=meta_nfo,
                parent_fileitem=parent_fileitem,
            )
            if not nfo_path or not getattr(base_item, "storage", None):
                return None

            try:
                file_item = self.storagechain.get_file_item(
                    storage=base_item.storage, path=nfo_path)
            except Exception as err:  # noqa: BLE001
                # 无法确认文件状态时保守跳过，避免静默覆盖已有 NFO。
                logger.warning(
                    f"占位刮削保护：检查 NFO 状态失败，跳过写入 {nfo_path} - {err}")
                return None

            existing_content: Optional[str] = None
            if file_item:
                existing_content = _read_existing_nfo(
                    self, base_item, nfo_path, file_item)
                if existing_content is None:
                    logger.warning(
                        f"占位刮削保护：现有 NFO 无法读取，按非占位保护跳过 {nfo_path}")
                    return None
                if not is_placeholder_nfo(existing_content):
                    logger.info(
                        f"占位刮削保护：已有非占位 NFO，跳过覆盖 {nfo_path}")
                    return None

            nfo_content = self.metadata_nfo(
                meta=meta,
                mediainfo=mediainfo,
                season=season_number,
                episode=episode_number,
            )
            if not nfo_content:
                logger.warn(f"{nfo_path.name} NFO 文件生成失败！")
                return None
            marked_content = mark_nfo(nfo_content)
            if file_item and existing_content == marked_content:
                logger.info(
                    f"占位刮削保护：占位 NFO 内容未变化，跳过写入 {nfo_path}")
                return None
            self._save_file(
                fileitem=base_item, path=nfo_path, content=marked_content)
            return None
        except Exception as err:  # noqa: BLE001
            logger.warning(
                f"占位刮削保护：NFO wrapper 异常，回退原始逻辑 - {err}")
            return _call_original()

    return _mark_wrapper(_scrape_nfo_generic, _OWNER_TOKEN)


def _make_should_scrape_wrapper(original: Any, chain_cls: Any) -> Any:
    def _should_scrape(*args, **kwargs):
        owner = None
        call_args = args
        call_kwargs = dict(kwargs)
        if args:
            first = args[0]
            if isinstance(chain_cls, type) and isinstance(first, chain_cls):
                owner = first
                call_args = args[1:]
            elif not hasattr(first, "is_skip") and len(args) >= 4:
                # 兼容非标准类/子类实例调用；正常选项对象带 is_skip。
                owner = first
                call_args = args[1:]
        elif "self" in call_kwargs:
            candidate = call_kwargs.pop("self")
            if isinstance(chain_cls, type) and isinstance(candidate, chain_cls):
                owner = candidate

        option = (call_args[0] if len(call_args) > 0
                  else call_kwargs.get("scraping_option"))
        file_exists = (call_args[1] if len(call_args) > 1
                       else call_kwargs.get("file_exists", False))
        global_overwrite = (call_args[2] if len(call_args) > 2
                            else call_kwargs.get("global_overwrite", False))
        state = getattr(owner, "_mp_placeholder_image_state", None) \
            if owner is not None else None
        if state in ("placeholder", "protected") and file_exists \
                and not getattr(option, "is_skip", False) \
                and hasattr(option, "is_skip"):
            if state == "placeholder":
                logger.info(
                    "占位刮削保护：NFO 为占位，允许覆盖已有单集图片")
                return True
            logger.info(
                "占位刮削保护：NFO 为非占位，保护已有单集图片不覆盖")
            return False
        return original(*call_args, **call_kwargs)

    return _mark_wrapper(_should_scrape, _OWNER_TOKEN)


def _detect_episode_image_state(chain: Any, current_fileitem: Any,
                                item_type: Any, parent_fileitem: Any,
                                meta_nfo: Any) -> Optional[str]:
    try:
        base_item, nfo_path = chain._get_target_fileitem_and_path(
            current_fileitem=current_fileitem,
            item_type=item_type,
            metadata_type=meta_nfo,
            parent_fileitem=parent_fileitem,
        )
    except Exception as err:  # noqa: BLE001
        logger.warning(f"占位刮削保护：解析单集 NFO 路径失败，按非占位保护 - {err}")
        return "protected"
    if not nfo_path or not getattr(base_item, "storage", None):
        return None
    try:
        file_item = chain.storagechain.get_file_item(
            storage=base_item.storage, path=nfo_path)
    except Exception as err:  # noqa: BLE001
        logger.warning(f"占位刮削保护：检查单集 NFO 失败 - {err}")
        return "protected"
    if not file_item:
        return None
    content = _read_existing_nfo(chain, base_item, nfo_path, file_item)
    if content is None:
        logger.warning(
            f"占位刮削保护：单集 NFO 无法读取，按非占位保护 {nfo_path}")
        return "protected"
    return "placeholder" if is_placeholder_nfo(content) else "protected"


def _make_images_wrapper(original: Any, chain_cls: Any, episode_target: Any,
                         meta_nfo: Any) -> Any:
    def _scrape_images_generic(
        self,
        current_fileitem,
        mediainfo,
        item_type,
        parent_fileitem=None,
        overwrite: bool = False,
        season_number=None,
        episode_number=None,
    ) -> None:
        if item_type != episode_target:
            return original(
                self, current_fileitem, mediainfo, item_type,
                parent_fileitem=parent_fileitem, overwrite=overwrite,
                season_number=season_number, episode_number=episode_number)

        state = None
        try:
            state = _detect_episode_image_state(
                self, current_fileitem, item_type, parent_fileitem, meta_nfo)
        except Exception as err:  # noqa: BLE001
            logger.warning(f"占位刮削保护：读取单集 NFO 状态异常 - {err}")
            state = None

        had_attr = hasattr(self, "_mp_placeholder_image_state")
        previous = getattr(self, "_mp_placeholder_image_state", None)
        try:
            setattr(self, "_mp_placeholder_image_state", state)
            return original(
                self, current_fileitem, mediainfo, item_type,
                parent_fileitem=parent_fileitem, overwrite=overwrite,
                season_number=season_number, episode_number=episode_number)
        except Exception as err:  # noqa: BLE001
            logger.warning(
                f"占位刮削保护：图片 wrapper 异常 - {err}")
            raise
        finally:
            if had_attr:
                setattr(self, "_mp_placeholder_image_state", previous)
            else:
                try:
                    delattr(self, "_mp_placeholder_image_state")
                except AttributeError:
                    pass

    return _mark_wrapper(_scrape_images_generic, _OWNER_TOKEN)


# ---------------------------------------------------------------------------
# 安装 / 卸载
# ---------------------------------------------------------------------------
def _extract_original(chain_cls: Any, method: str,
                      attr_name: str) -> Any:
    raw = chain_cls.__dict__.get(method)
    if isinstance(raw, staticmethod):
        current = raw.__func__
    else:
        current = getattr(chain_cls, method, None)
    if getattr(current, _WRAPPER_FLAG, False):
        stored = getattr(chain_cls, attr_name, None)
        if isinstance(stored, staticmethod):
            stored = stored.__func__
        return stored
    if callable(current):
        setattr(chain_cls, attr_name, current)
        return current
    return None


def install() -> bool:
    """安装全局占位刮削保护；失败不抛到插件外。幂等。"""
    try:
        from app.chain.scraping import ScrapingChain
        from app.schemas.types import ScrapingMetadata, ScrapingTarget
    except Exception as err:  # noqa: BLE001
        logger.warning(f"占位刮削保护：无法加载 MP 刮削链，稍后重试 - {err}")
        return False

    with _INSTALL_LOCK:
        try:
            current_nfo = getattr(ScrapingChain, "_scrape_nfo_generic", None)
            current_should = getattr(ScrapingChain, "_should_scrape", None)
            current_images = getattr(
                ScrapingChain, "_scrape_images_generic", None)
            if all(getattr(fn, _WRAPPER_FLAG, False)
                   and getattr(fn, "_vrm_placeholder_guard_owner", None)
                   is _OWNER_TOKEN
                   for fn in (current_nfo, current_should, current_images)):
                return True

            orig_nfo = _extract_original(
                ScrapingChain, "_scrape_nfo_generic", _ATTR_NFO)
            orig_should = _extract_original(
                ScrapingChain, "_should_scrape", _ATTR_SHOULD)
            orig_images = _extract_original(
                ScrapingChain, "_scrape_images_generic", _ATTR_IMAGES)
            if not callable(orig_nfo) or not callable(orig_should) \
                    or not callable(orig_images):
                logger.warning(
                    "占位刮削保护：未找到原始刮削链方法，跳过安装")
                return False

            raw_should = ScrapingChain.__dict__.get("_should_scrape")
            if getattr(current_should, _WRAPPER_FLAG, False):
                is_static = bool(getattr(
                    ScrapingChain, _ATTR_SHOULD_STATIC, True))
            else:
                is_static = isinstance(raw_should, staticmethod)
                setattr(ScrapingChain, _ATTR_SHOULD_STATIC, is_static)

            ScrapingChain._scrape_nfo_generic = _make_nfo_wrapper(
                orig_nfo, ScrapingChain, ScrapingMetadata.NFO)
            # 安装为非 staticmethod 的普通函数：self._should_scrape(...)
            # 绑定 self 后 wrapper 能读取实例上的临时占位状态；
            # 同时兼容 ScrapingChain._should_scrape(...) 类调用。
            ScrapingChain._should_scrape = _make_should_scrape_wrapper(
                orig_should, ScrapingChain)
            ScrapingChain._scrape_images_generic = _make_images_wrapper(
                orig_images, ScrapingChain, ScrapingTarget.EPISODE,
                ScrapingMetadata.NFO)
            return True
        except Exception as err:  # noqa: BLE001
            logger.warning(f"占位刮削保护：安装异常 - {err}")
            return False


def uninstall() -> bool:
    """还原原始刮削链方法；幂等，找不到宿主时安全返回 False。"""
    try:
        from app.chain.scraping import ScrapingChain
    except Exception as err:  # noqa: BLE001
        logger.warning(f"占位刮削保护：无法加载 MP 刮削链，跳过卸载 - {err}")
        return False

    with _INSTALL_LOCK:
        try:
            restored = 0
            for method, attr_name in (
                ("_scrape_nfo_generic", _ATTR_NFO),
                ("_should_scrape", _ATTR_SHOULD),
                ("_scrape_images_generic", _ATTR_IMAGES),
            ):
                stored = getattr(ScrapingChain, attr_name, None)
                if isinstance(stored, staticmethod):
                    stored = stored.__func__
                current = getattr(ScrapingChain, method, None)
                if callable(stored) and getattr(
                        current, _WRAPPER_FLAG, False):
                    if method == "_should_scrape":
                        is_static = bool(getattr(
                            ScrapingChain, _ATTR_SHOULD_STATIC, True))
                        setattr(ScrapingChain, method,
                                staticmethod(stored) if is_static else stored)
                    else:
                        setattr(ScrapingChain, method, stored)
                    restored += 1
                if hasattr(ScrapingChain, attr_name):
                    try:
                        delattr(ScrapingChain, attr_name)
                    except Exception:  # noqa: BLE001
                        pass
            if hasattr(ScrapingChain, _ATTR_SHOULD_STATIC):
                try:
                    delattr(ScrapingChain, _ATTR_SHOULD_STATIC)
                except Exception:  # noqa: BLE001
                    pass
            return True
        except Exception as err:  # noqa: BLE001
            logger.warning(f"占位刮削保护：卸载异常 - {err}")
            return False


def is_installed() -> bool:
    """当前是否已安装（用于诊断/测试）。"""
    try:
        from app.chain.scraping import ScrapingChain
    except Exception:  # noqa: BLE001
        return False
    current = getattr(ScrapingChain, "_scrape_nfo_generic", None)
    return bool(getattr(current, _WRAPPER_FLAG, False))
