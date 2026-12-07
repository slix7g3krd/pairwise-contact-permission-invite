import pytest
import mobile.contact as mod

CASES = [
    ("ctp_permission_onboard", (1,)),
    ("ctp_settings_jump", (1,)),
    ("ctp_number_normalize", (1,)),
    ("ctp_standard_format", (1,)),
    ("ctp_account_isolate", (1,)),
    ("ctp_cache_clear", (1,)),
    ("load_contact", (1,)),
    ("build_contact", (1,)),
    ("render_contact", (1,)),
    ("validate_contact", (1,)),
    ("metrics_contact", (1,)),
    ("audit_contact", (1,)),
    ("fallback_contact", (1,)),
    ("determinism_contact", (1,)),
    ("replay_contact", (1,)),
]

@pytest.mark.parametrize("fn_name,args", CASES)
def test_contract(fn_name, args):
    fn = getattr(mod, fn_name)
    assert fn(*args) is not None
