"""六个修复点的场景回归测试，对应用户反馈的六类故障。

运行：python -m pytest tests/test_fixes.py -q
"""

import mobile.contact as mod
from mobile.contact import (
    ContactStore,
    PERM_DENIED,
    PERM_GRANTED,
    PERM_NOT_DETERMINED,
    PERM_PERMANENTLY_DENIED,
    ctp_account_isolate,
    ctp_cache_clear,
    ctp_number_normalize,
    ctp_permission_onboard,
    ctp_settings_jump,
    ctp_standard_format,
    determinism_contact,
    load_contact,
    replay_contact,
    render_contact,
    validate_contact,
)


# --- 修复点 1：首屏按授权引导 ----------------------------------------------
def test_first_launch_shows_guide_instead_of_blank_list():
    view = ctp_permission_onboard(PERM_NOT_DETERMINED)
    assert view["show_guide"] is True
    assert view["show_empty_list"] is False
    assert view["system_prompt"] is True
    assert view["action"] == "request_system_permission"

    # load_contact 首屏未授权时必须带引导，而不是空白列表
    store = ContactStore()
    store.login("u1")
    screen = load_contact("u1", permission=PERM_NOT_DETERMINED, store=store)
    assert screen["contacts"] == []
    assert screen["onboard"]["show_guide"] is True
    assert render_contact(screen)["view"] == "permission_guide"


# --- 修复点 2：拒绝（含永久拒绝）按设置跳转，不再弹无效系统框 ---------------
def test_denied_and_permanently_denied_jump_to_settings():
    for state in (PERM_DENIED, PERM_PERMANENTLY_DENIED):
        view = ctp_permission_onboard(state, "ios")
        assert view["settings_jump"] is True
        assert view["system_prompt"] is False
        jump = ctp_settings_jump(state, "ios")
        assert jump["jumpable"] is True
        assert jump["settings_url"] == "app-settings:"

    android = ctp_settings_jump(PERM_PERMANENTLY_DENIED, "android")
    assert android["settings_url"] == "android.settings.APPLICATION_DETAILS_SETTINGS"

    granted = ctp_settings_jump(PERM_GRANTED)
    assert granted["jumpable"] is False


# --- 修复点 3：搜索按号码归一（空格/连字符/前缀差异都能匹配） ---------------
def test_search_with_spaced_number_matches_normalized_contact():
    assert ctp_number_normalize("138 0013 8000") == "8613800138000"
    assert ctp_number_normalize("+86 138-0013-8000") == "8613800138000"
    assert ctp_number_normalize("008613800138000") == "8613800138000"

    store = ContactStore()
    store.login("u1")
    store.set_permission(PERM_GRANTED, account_id="u1")
    store.upsert_contacts(
        "u1",
        [
            {"name": "张三", "number": "138 0013 8000"},
            {"name": "李四", "number": "139 1111 2222"},
        ],
    )

    # 带空格的查询词必须能搜到
    result = load_contact("u1", query="138 0013 8000", permission=PERM_GRANTED, store=store)
    assert len(result["contacts"]) == 1
    assert result["contacts"][0]["name"] == "张三"

    # 片段搜索（>=3 位数字走尾部匹配）
    result = load_contact("u1", query="8000", permission=PERM_GRANTED, store=store)
    assert {c["name"] for c in result["contacts"]} == {"张三"}

    # 名称搜索
    result = load_contact("u1", query="李四", permission=PERM_GRANTED, store=store)
    assert len(result["contacts"]) == 1


# --- 修复点 4：邀请按 E.164 标准格式 ----------------------------------------
def test_invite_uses_e164_standard_format():
    assert ctp_standard_format("138 0013 8000") == "+8613800138000"
    assert ctp_standard_format("(138) 0013-8000") == "+8613800138000"
    assert ctp_standard_format("+852 9123 4567") == "+85291234567"

    check = validate_contact("138 0013 8000")
    assert check["valid"] is True
    assert check["e164"] == "+8613800138000"
    assert validate_contact("2380013800")["valid"] is False


# --- 修复点 5：数据按账号隔离 -----------------------------------------------
def test_contacts_are_isolated_between_accounts():
    store = ContactStore()
    a = ctp_account_isolate(
        "accountA",
        [{"name": "A 的好友", "number": "138 0013 8000"}],
        store=store,
    )
    assert a["isolated"] is True
    assert a["namespace"] == "contact:accountA"
    assert a["total"] == 1

    b = ctp_account_isolate(
        "accountB",
        [{"name": "B 的好友", "number": "139 1111 2222"}],
        store=store,
    )
    assert b["total"] == 1
    assert b["contacts"][0]["name"] == "B 的好友"

    # 两个账号互相看不到对方的联系人
    assert {c["normalized"] for c in store.get_contacts("accountA")} == {"8613800138000"}
    assert {c["normalized"] for c in store.get_contacts("accountB")} == {"8613911112222"}


# --- 修复点 6：缓存按退出清空 -----------------------------------------------
def test_logout_clears_cache_but_keeps_isolated_persistence():
    store = ContactStore()
    store.login("u1")
    store.set_permission(PERM_GRANTED, account_id="u1")
    store.upsert_contacts("u1", [{"name": "张三", "number": "138 0013 8000"}])

    # 首次加载回写缓存
    first = load_contact("u1", permission=PERM_GRANTED, store=store)
    assert first["from_cache"] is False
    second = load_contact("u1", permission=PERM_GRANTED, store=store)
    assert second["from_cache"] is True

    cleared = ctp_cache_clear("u1", store=store)
    assert cleared["cleared"] is True
    assert cleared["cache_size"] == 0
    assert store.active_account() is None
    # 隔离桶内的持久联系人保留，重新登录仍可访问
    assert cleared["contacts_preserved"] == 1

    # 重新登录后缓存已空，需重新加载
    store.login("u1")
    third = load_contact("u1", permission=PERM_GRANTED, store=store)
    assert third["from_cache"] is False
    assert third["total"] == 1


# --- 支撑能力：确定性、降级、重放 -------------------------------------------
def test_determinism_and_replay_end_to_end():
    records = [
        {"name": "李四", "number": "139 1111 2222"},
        {"name": "张三", "number": "138 0013 8000"},
    ]
    once = determinism_contact(records)
    again = determinism_contact(list(reversed(records)))
    assert [c["normalized"] for c in once] == [c["normalized"] for c in again]
    assert once[0]["name"] == "张三"  # 按归一号码排序

    snapshot = replay_contact(
        [
            {"type": "login", "account_id": "u1"},
            {"type": "permission", "account_id": "u1", "state": PERM_GRANTED},
            {"type": "upsert", "account_id": "u1", "contacts": records},
            {"type": "search", "account_id": "u1", "query": "138 0013 8000"},
            {"type": "logout", "account_id": "u1"},
        ]
    )
    assert snapshot["steps"][3]["result"]["hits"] == 1
    assert snapshot["active_account"] is None
    assert snapshot["audit"][-1]["event"] == "cache_clear"
