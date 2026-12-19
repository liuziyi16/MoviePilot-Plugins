"""v1.13.x：VRM 插件内占位刮削保护（NFO 标记 + NFO/单集图片 wrapper）。"""
from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import placeholder_guard as pg  # noqa: E402


REAL_NFO = """<?xml version="1.0" encoding="utf-8" standalone="yes"?>
<episodedetails>
  <title>第1期上：看见蔚蓝生机</title>
  <plot><![CDATA[真实剧情 <b>含标签</b> 与 & 符号]]></plot>
  <lockdata>false</lockdata>
  <tmdbid>12345</tmdbid>
  <uniqueid type="tmdb">12345</uniqueid>
</episodedetails>
"""

PLACEHOLDER_NFO = """<?xml version="1.0" encoding="utf-8"?>
<episodedetails>
  <title>第 21 集</title>
  <plot></plot>
  <tmdbid>12345</tmdbid>
  <uniqueid type="tmdb">12345</uniqueid>
</episodedetails>
"""


def test_real_nfo_is_not_placeholder():
    assert pg.is_placeholder_nfo(REAL_NFO) is False


def test_placeholder_episode_title_is_placeholder():
    assert pg.is_placeholder_nfo(PLACEHOLDER_NFO) is True
    for title in ("第21集", "第 21 集", "Episode 7", "episode 12"):
        content = (
            "<episodedetails><title>"
            f"{title}"
            "</title><tmdbid>1</tmdbid></episodedetails>"
        )
        assert pg.is_placeholder_nfo(content) is True


def test_empty_title_is_placeholder():
    assert pg.is_placeholder_nfo(
        "<episodedetails><title></title><tmdbid>1</tmdbid></episodedetails>"
    ) is True
    assert pg.is_placeholder_nfo(
        "<movie><title>   </title><tmdbid>1</tmdbid></movie>"
    ) is True
    assert pg.is_placeholder_nfo(
        "<season><title /></season>"
    ) is True


def test_missing_tmdb_identity_is_placeholder():
    assert pg.is_placeholder_nfo(
        "<episodedetails><title>真实标题</title></episodedetails>"
    ) is True
    assert pg.is_placeholder_nfo(
        "<movie><title>真实电影</title></movie>"
    ) is True
    assert pg.is_placeholder_nfo(
        "<tvshow><title>真实剧名</title></tvshow>"
    ) is True
    # uniqueid type=tmdb 也算有身份
    assert pg.is_placeholder_nfo(
        "<episodedetails><title>真实标题</title>"
        '<uniqueid type="tmdb">99</uniqueid></episodedetails>'
    ) is False
    # season 不要求 tmdb 身份
    assert pg.is_placeholder_nfo(
        "<season><title>第 1 季</title></season>"
    ) is False


def test_explicit_marker_true_false():
    true_nfo = REAL_NFO.replace(
        "<lockdata>false</lockdata>",
        "<lockdata>false</lockdata><mp_scrape_placeholder>true"
        "</mp_scrape_placeholder>",
    )
    assert pg.is_placeholder_nfo(true_nfo) is True
    # 显式 false 即使启发式看似占位也按非占位
    false_nfo = PLACEHOLDER_NFO.replace(
        "<plot></plot>", "<plot></plot><mp_scrape_placeholder>false"
        "</mp_scrape_placeholder>",
    )
    assert pg.is_placeholder_nfo(false_nfo) is False
    assert pg.is_placeholder_nfo(
        "<episodedetails><title>第 21 集</title>"
        "<mp_scrape_placeholder>1</mp_scrape_placeholder></episodedetails>"
    ) is True


def test_lockdata_true_is_not_placeholder():
    content = (
        "<episodedetails><title>第 21 集</title>"
        "<lockdata>true</lockdata></episodedetails>"
    )
    assert pg.is_placeholder_nfo(content) is False


def test_parse_failure_and_unknown_root_are_not_placeholder():
    assert pg.is_placeholder_nfo("<episodedetails><title>") is False
    assert pg.is_placeholder_nfo("") is False
    assert pg.is_placeholder_nfo(
        "<musicvideo><title></title></musicvideo>"
    ) is False


def test_mark_nfo_preserves_declaration_cdata_order_and_idempotent():
    marked = pg.mark_nfo(REAL_NFO)
    assert marked.startswith('<?xml version="1.0"')
    assert "<![CDATA[真实剧情 <b>含标签</b> 与 & 符号]]>" in marked
    assert "<mp_scrape_placeholder>false</mp_scrape_placeholder>" in marked
    assert "<title>第1期上：看见蔚蓝生机</title>" in marked
    assert '<uniqueid type="tmdb">12345</uniqueid>' in marked
    order = [
        marked.index("<title>"),
        marked.index("<plot>"),
        marked.index("<uniqueid"),
        marked.index("<mp_scrape_placeholder>"),
        marked.index("</episodedetails>"),
    ]
    assert order == sorted(order)
    assert pg.mark_nfo(marked) == marked


def test_mark_nfo_placeholder_true_and_old_marker_recomputed():
    marked = pg.mark_nfo(PLACEHOLDER_NFO)
    assert "<mp_scrape_placeholder>true</mp_scrape_placeholder>" in marked
    assert pg.mark_nfo(marked) == marked

    # 旧标记 true 但去标记后已非占位 -> 重判为 false
    stale = REAL_NFO.replace(
        "</episodedetails>",
        "  <mp_scrape_placeholder>true</mp_scrape_placeholder>\n"
        "</episodedetails>",
    )
    fixed = pg.mark_nfo(stale)
    assert "<mp_scrape_placeholder>false</mp_scrape_placeholder>" in fixed
    assert "true</mp_scrape_placeholder>" not in fixed
    assert fixed.count("mp_scrape_placeholder") == 2  # 开/闭标签各一


def test_mark_nfo_preserves_bom_and_returns_invalid_unchanged():
    bom_content = "\ufeff" + REAL_NFO
    marked = pg.mark_nfo(bom_content)
    assert marked.startswith("\ufeff<?xml")
    assert pg.is_placeholder_nfo(marked) is False
    broken = "<episodedetails><title>x</title>"
    assert pg.mark_nfo(broken) == broken


def test_should_write_nfo_rules():
    # 缺失允许
    assert pg.should_write_nfo(False, False, False) is True
    # 已有占位允许覆盖
    assert pg.should_write_nfo(True, True, False) is True
    # 已有非占位拒绝
    assert pg.should_write_nfo(True, False, False) is False
    # skip 一律拒绝
    assert pg.should_write_nfo(False, False, True) is False
    assert pg.should_write_nfo(True, True, True) is False
    assert pg.should_write_nfo(True, False, True) is False


# ---------------------------------------------------------------------------
# wrapper / 安装卸载测试（stub app.chain.scraping）
# ---------------------------------------------------------------------------
class _FakeEnum:
    def __init__(self, value):
        self.value = value

    def __repr__(self):
        return self.value


ScrapingMetadata = SimpleNamespace(NFO=_FakeEnum("nfo"), THUMB=_FakeEnum("thumb"))
ScrapingTarget = SimpleNamespace(
    EPISODE=_FakeEnum("episode"), SEASON=_FakeEnum("season"),
    TV=_FakeEnum("tv"), MOVIE=_FakeEnum("movie"))


class _FakeOption:
    def __init__(self, is_skip=False, is_overwrite=False):
        self.is_skip = is_skip
        self.is_overwrite = is_overwrite
        self.policy = SimpleNamespace(value="skip" if is_skip else "missing")


class _FakePolicies:
    def __init__(self, nfo_option=None, image_option=None):
        self.nfo_option = nfo_option or _FakeOption()
        self.image_option = image_option or _FakeOption()

    def option(self, item_type, metadata):
        if metadata is ScrapingMetadata.NFO:
            return self.nfo_option
        return self.image_option


class _FakeStorage:
    def __init__(self, files):
        self.files = set(Path(p) for p in files)

    def get_file_item(self, storage=None, path=None):
        candidate = Path(path)
        if candidate in self.files and candidate.exists():
            return SimpleNamespace(storage=storage, path=str(candidate))
        return None


def _make_chain_cls(tmp_path, *, nfo_files=(), nfo_output=REAL_NFO,
                    nfo_option=None, image_option=None, image_exists=False):
    class FakeChain:
        def __init__(self):
            self.scraping_policies = _FakePolicies(nfo_option, image_option)
            self.storagechain = _FakeStorage(nfo_files or ["__none__"])
            self.saved = []
            self.original_nfo_calls = 0
            self.image_should_results = []

        def _get_target_fileitem_and_path(
            self, current_fileitem, item_type, metadata_type,
            filename_hint=None, parent_fileitem=None,
        ):
            base_item = SimpleNamespace(storage="local", path=str(tmp_path))
            path = Path(current_fileitem.path).with_suffix(
                ".nfo" if metadata_type is ScrapingMetadata.NFO else ".jpg")
            return base_item, path

        def metadata_nfo(self, meta=None, mediainfo=None, season=None,
                         episode=None):
            return nfo_output

        def _save_file(self, fileitem=None, path=None, content=None):
            self.saved.append((Path(path), content))

        @staticmethod
        def _should_scrape(scraping_option, file_exists,
                           global_overwrite=False):
            if scraping_option.is_skip:
                return False
            if not file_exists:
                return True
            return bool(scraping_option.is_overwrite or global_overwrite)

        def _scrape_nfo_generic(
            self, current_fileitem, meta, mediainfo, item_type,
            parent_fileitem=None, overwrite=False, season_number=None,
            episode_number=None,
        ):
            self.original_nfo_calls += 1

        def _scrape_images_generic(
            self, current_fileitem, mediainfo, item_type,
            parent_fileitem=None, overwrite=False, season_number=None,
            episode_number=None,
        ):
            result = self._should_scrape(
                self.scraping_policies.image_option,
                image_exists, overwrite)
            self.image_should_results.append(result)

    return FakeChain


@contextmanager
def _host(monkeypatch, chain_cls):
    app_mod = types.ModuleType("app")
    chain_pkg = types.ModuleType("app.chain")
    scraping_mod = types.ModuleType("app.chain.scraping")
    schemas_mod = types.ModuleType("app.schemas")
    types_mod = types.ModuleType("app.schemas.types")
    scraping_mod.ScrapingChain = chain_cls
    types_mod.ScrapingMetadata = ScrapingMetadata
    types_mod.ScrapingTarget = ScrapingTarget
    chain_pkg.scraping = scraping_mod
    schemas_mod.types = types_mod
    app_mod.chain = chain_pkg
    app_mod.schemas = schemas_mod
    for name, module in (
        ("app", app_mod), ("app.chain", chain_pkg),
        ("app.chain.scraping", scraping_mod), ("app.schemas", schemas_mod),
        ("app.schemas.types", types_mod),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    if hasattr(chain_cls, "ScrapingChain"):
        delattr(chain_cls, "ScrapingChain")
    assert pg.install() is True
    try:
        yield scraping_mod
    finally:
        pg.uninstall()


def test_install_uninstall_idempotent_and_restores_staticmethod(
        monkeypatch, tmp_path):
    chain_cls = _make_chain_cls(tmp_path)
    orig_nfo = chain_cls._scrape_nfo_generic
    orig_should = chain_cls._should_scrape
    orig_images = chain_cls._scrape_images_generic

    with _host(monkeypatch, chain_cls):
        assert pg.install() is True
        # 热重载式重复 install 不应把 wrapper 当 original
        assert pg.install() is True
        assert pg.is_installed() is True
        assert getattr(chain_cls._scrape_nfo_generic, pg._WRAPPER_FLAG) is True
        assert getattr(chain_cls._should_scrape, pg._WRAPPER_FLAG) is True
        assert getattr(chain_cls._scrape_images_generic, pg._WRAPPER_FLAG) is True
        # 类调用方式仍可用（静态行为兼容）
        assert chain_cls._should_scrape(_FakeOption(), False, False) is True
        assert chain_cls._should_scrape(_FakeOption(), True, False) is False

    assert chain_cls._scrape_nfo_generic is orig_nfo
    assert chain_cls._should_scrape is orig_should
    assert chain_cls._scrape_images_generic is orig_images
    assert isinstance(chain_cls.__dict__["_should_scrape"], staticmethod)
    assert pg.is_installed() is False
    # 再次卸载幂等
    assert pg.uninstall() is True


def test_install_failure_is_swallowed_when_host_missing(monkeypatch):
    for name in ("app", "app.chain", "app.chain.scraping",
                 "app.schemas", "app.schemas.types"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    # 无真实 app 包时不能抛到插件初始化外
    assert pg.install() in (True, False)
    pg.uninstall()


def test_nfo_wrapper_refuses_non_placeholder_even_overwrite(
        monkeypatch, tmp_path):
    nfo_path = tmp_path / "video.nfo"
    nfo_path.write_text(REAL_NFO, encoding="utf-8")
    chain_cls = _make_chain_cls(tmp_path, nfo_files=[nfo_path])
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE, overwrite=True)
        assert chain.saved == []
        assert chain.original_nfo_calls == 0
        assert nfo_path.read_text(encoding="utf-8") == REAL_NFO


def test_nfo_wrapper_overwrites_placeholder_and_marks(
        monkeypatch, tmp_path):
    nfo_path = tmp_path / "video.nfo"
    nfo_path.write_text(PLACEHOLDER_NFO, encoding="utf-8")
    new_nfo = REAL_NFO.replace("第1期上：看见蔚蓝生机", "第1期上：新标题")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], nfo_output=new_nfo,
        nfo_option=_FakeOption(is_overwrite=False))
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE, overwrite=False)
        assert len(chain.saved) == 1
        saved_path, saved_content = chain.saved[0]
        assert saved_path == nfo_path
        assert "<mp_scrape_placeholder>false</mp_scrape_placeholder>" in saved_content
        assert "新标题" in saved_content
        assert pg.is_placeholder_nfo(saved_content) is False


def test_nfo_wrapper_missing_file_generates_and_marks(
        monkeypatch, tmp_path):
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[], nfo_output=PLACEHOLDER_NFO)
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE, overwrite=False)
        assert len(chain.saved) == 1
        _, saved_content = chain.saved[0]
        assert "<mp_scrape_placeholder>true</mp_scrape_placeholder>" in saved_content


def test_nfo_wrapper_skips_identical_placeholder_content(
        monkeypatch, tmp_path):
    # 现有占位 NFO 已是宿主输出（带 true 标记），新生成内容重新标记后
    # 完全相同 -> 跳过重复写入；随后落盘变为带 false 标记的真实 NFO -> 受保护。
    marked_placeholder = pg.mark_nfo(PLACEHOLDER_NFO)
    nfo_path = tmp_path / "video.nfo"
    nfo_path.write_text(marked_placeholder, encoding="utf-8")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], nfo_output=PLACEHOLDER_NFO)
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE)
        assert chain.saved == []

    # 生成内容变为真实 NFO（标记 false）-> 占位 NFO 允许覆盖写入一次
    chain_cls2 = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], nfo_output=REAL_NFO)
    with _host(monkeypatch, chain_cls2):
        chain2 = chain_cls2()
        chain2._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE)
        assert len(chain2.saved) == 1
        saved_content = chain2.saved[0][1]
        assert "<mp_scrape_placeholder>false</mp_scrape_placeholder>" in saved_content
        # 落盘后已是真实 NFO：再跑不覆盖
        nfo_path.write_text(saved_content, encoding="utf-8")
        chain3 = chain_cls2()
        chain3._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE)
        assert chain3.saved == []


def test_nfo_wrapper_respects_skip(monkeypatch, tmp_path):
    nfo_path = tmp_path / "video.nfo"
    nfo_path.write_text(PLACEHOLDER_NFO, encoding="utf-8")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path],
        nfo_option=_FakeOption(is_skip=True))
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_nfo_generic(
            SimpleNamespace(path=str(tmp_path / "video.mkv")),
            None, None, ScrapingTarget.EPISODE)
        assert chain.saved == []
        assert chain.original_nfo_calls == 1


def test_image_wrapper_placeholder_allows_overwrite_and_protected_refuses(
        monkeypatch, tmp_path):
    video = tmp_path / "video.mkv"
    nfo_path = tmp_path / "video.nfo"

    # 占位 NFO：已有图片也允许覆盖（overwrite=False）
    nfo_path.write_text(PLACEHOLDER_NFO, encoding="utf-8")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], image_exists=True)
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_images_generic(
            SimpleNamespace(path=str(video)), None, ScrapingTarget.EPISODE,
            overwrite=False)
        assert chain.image_should_results == [True]
        assert not hasattr(chain, "_mp_placeholder_image_state")

    # 非占位 NFO：已有图片即使 overwrite=True 也拒绝覆盖
    nfo_path.write_text(REAL_NFO, encoding="utf-8")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], image_exists=True,
        image_option=_FakeOption(is_overwrite=True))
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_images_generic(
            SimpleNamespace(path=str(video)), None, ScrapingTarget.EPISODE,
            overwrite=True)
        assert chain.image_should_results == [False]
        assert not hasattr(chain, "_mp_placeholder_image_state")


def test_image_wrapper_missing_image_and_non_episode_untouched(
        monkeypatch, tmp_path):
    video = tmp_path / "video.mkv"
    nfo_path = tmp_path / "video.nfo"

    # 非占位 NFO 但图片不存在 -> 仍按原逻辑允许写入
    nfo_path.write_text(REAL_NFO, encoding="utf-8")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], image_exists=False)
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_images_generic(
            SimpleNamespace(path=str(video)), None, ScrapingTarget.EPISODE,
            overwrite=False)
        assert chain.image_should_results == [True]

    # 非 EPISODE 类型不读取单集 NFO 状态
    chain2_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], image_option=_FakeOption(is_skip=True))
    with _host(monkeypatch, chain2_cls):
        chain2 = chain2_cls()
        chain2._scrape_images_generic(
            SimpleNamespace(path=str(video)), None, ScrapingTarget.MOVIE,
            overwrite=True)
        assert chain2.image_should_results == [False]
        assert not hasattr(chain2, "_mp_placeholder_image_state")


def test_image_wrapper_does_not_override_skip_option(
        monkeypatch, tmp_path):
    video = tmp_path / "video.mkv"
    nfo_path = tmp_path / "video.nfo"
    nfo_path.write_text(PLACEHOLDER_NFO, encoding="utf-8")
    chain_cls = _make_chain_cls(
        tmp_path, nfo_files=[nfo_path], image_exists=True,
        image_option=_FakeOption(is_skip=True))
    with _host(monkeypatch, chain_cls):
        chain = chain_cls()
        chain._scrape_images_generic(
            SimpleNamespace(path=str(video)), None, ScrapingTarget.EPISODE,
            overwrite=True)
        assert chain.image_should_results == [False]
