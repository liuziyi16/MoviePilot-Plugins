"""v1.16.0 契约类型包含兼容测试。

规则：精确类型优先；精确无命中时，类型词只要存在包含关系即可兼容，
但完整内容键仍必须唯一命中，避免猜号/歧义。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PLUGIN_DIR = ROOT / "plugins.v3" / "varietyresourcemanager"
sys.path.insert(0, str(PLUGIN_DIR))

import canonical as cn  # noqa: E402


def _entry(kind: str, *, period: int = 4, episode: int = 168):
    return {
        "content_key": [4, period, "", kind],
        "season": 0, "episode": episode,
        "title": f"第4季 第{period}期{kind}",
        "tmdb_episode_id": 8077379,
        "rel_path": cn.rel_path_for("现在就出发", "2023", 0, episode,
                                    f"第4季 第{period}期{kind}"),
        "title_locked": True, "contract_version": 1,
    }


def _contract(entries):
    return cn.new_contract(
        "sub35", entries, sub_id=35, tmdb_id=231620, season=4,
        show="现在就出发", year="2023", version=1)


def test_containment_matches_generic_type_when_unique():
    contract = _contract([_entry("花絮特辑")])
    got = cn.contract_lookup(contract, 4, 4, "", "特辑")
    assert got and got["episode"] == 168
    name = ("现在就出发.特辑.Natural.High.S04E04.Special.2026."
            "2160p.TX.WEB-DL.H265.DDP2.0-ADWeb.mkv")
    target = cn.resolve_contract_target(contract, name, default_season=4)
    assert target and target["content_key"] == [4, 4, "", "花絮特辑"]


def test_exact_match_wins_over_containment():
    contract = _contract([
        _entry("花絮", episode=168),
        _entry("花絮特辑", episode=169),
    ])
    exact = cn.contract_lookup(contract, 4, 4, "", "花絮")
    assert exact and exact["content_key"] == [4, 4, "", "花絮"]
    wide = cn.contract_lookup(contract, 4, 4, "", "花絮特辑")
    assert wide and wide["content_key"] == [4, 4, "", "花絮特辑"]


def test_ambiguous_containment_returns_none():
    contract = _contract([
        _entry("花絮特辑", episode=168),
        _entry("幕后特辑", episode=169),
    ])
    assert cn.contract_lookup(contract, 4, 4, "", "特辑") is None
    assert cn.resolve_contract_target(
        contract, "现在就出发.特辑.S04E04.Special.mkv",
        default_season=4) is None


def test_containment_does_not_cross_content_key():
    contract = _contract([_entry("花絮特辑", period=5, episode=176)])
    assert cn.contract_lookup(contract, 4, 4, "", "特辑") is None
    assert cn.contract_lookup(contract, 4, 5, "", "特辑")["episode"] == 176
