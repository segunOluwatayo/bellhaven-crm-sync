import pytest

from bellhaven_sync.apply import ApplyError, apply_proposal
from bellhaven_sync.matcher import build_proposals
from bellhaven_sync.store import Store
from tests.test_matcher import BH, PARENTS, acc, loc


class FakeCRM:
    def __init__(self, accounts):
        self.accounts = {a["account_id"]: dict(a) for a in accounts}
        self.calls = []
        self.n = 0

    def get_account(self, aid):
        return dict(self.accounts[aid])

    def update_account(self, aid, fields):
        self.calls.append(("PATCH", aid, fields))
        self.accounts[aid].update(fields)
        return {"account_id": aid, "message": "updated", "fields": list(fields)}

    def create_account(self, fields):
        self.n += 1
        aid = f"001NEW{self.n}"
        self.calls.append(("POST", aid, fields))
        self.accounts[aid] = {"account_id": aid, **fields}
        return {"account_id": aid}

    def list_accounts(self, **f):
        return [a for a in self.accounts.values()
                if all(str(a.get(k if k != "zip" else "billing_zip", "")) == str(v) for k, v in f.items())]


def _setup(tmp_path, accounts, locations):
    store = Store(tmp_path / "s.db")
    r = build_proposals(locations, PARENTS + accounts, [], BH)
    store.upsert_proposals(1, r.proposals)
    return store, FakeCRM(PARENTS + accounts), store.list_proposals("pending")


def test_chow_creates_new_and_only_touches_pointer_on_old(tmp_path):
    old = acc("001A", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883", parent="001CT",
              parent_name="Cedar Trail", rev=84000, ar=12400, care="Skilled Nursing")
    store, crm, [p] = _setup(tmp_path, [old], [loc("t", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883",
                                                   care=("Short-Term Rehabilitation & Nursing",))])
    res = apply_proposal(crm, store, p, reviewer="t")
    assert [c[0] for c in crm.calls] == ["POST", "PATCH"]
    assert crm.calls[0][2]["parent_id"] == BH
    assert crm.calls[1] == ("PATCH", "001A", {"chow_current_account": res["created_account_id"]})
    assert crm.accounts["001A"]["parent_id"] == "001CT"  # old parent untouched
    assert store.get_proposal(p["fingerprint"])["status"] == "applied"


def test_chow_retry_does_not_create_twice(tmp_path):
    old = acc("001A", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883", parent="001CT",
              parent_name="Cedar Trail", rev=84000, ar=12400, care="Skilled Nursing")
    store, crm, [p] = _setup(tmp_path, [old], [loc("t", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883",
                                                   care=("Short-Term Rehabilitation & Nursing",))])
    real_update = crm.update_account
    crm.update_account = lambda *a: (_ for _ in ()).throw(ApplyError("network down"))
    with pytest.raises(ApplyError):
        apply_proposal(crm, store, p)
    crm.update_account = real_update
    apply_proposal(crm, store, store.get_proposal(p["fingerprint"]))
    assert sum(1 for c in crm.calls if c[0] == "POST") == 1


def test_reparent_refused_if_billing_lock_appears(tmp_path):
    a = acc("001A", "Bellhaven of Lima", "3115 N Cole St", "Lima", "OH", "45801", parent="001HV", parent_name="Harborview")
    store, crm, [p] = _setup(tmp_path, [a], [loc("l", "Bellhaven of Lima", "3115 N Cole St", "Lima", "OH", "45801")])
    crm.accounts["001A"].update(lifetime_revenue=100, outstanding_ar=50)
    with pytest.raises(ApplyError, match="CHOW"):
        apply_proposal(crm, store, p)
    assert crm.calls == [] and store.get_proposal(p["fingerprint"])["status"] == "failed"


def test_refuses_when_crm_drifted(tmp_path):
    a = acc("001A", "Riverbend Manor", "150 River St", "Chagrin Falls", "OH", "44022")
    store, crm, [p] = _setup(tmp_path, [a], [loc("c", "Bellhaven of Chagrin Falls", "150 River St", "Chagrin Falls", "OH", "44022")])
    crm.accounts["001A"]["name"] = "Someone Else Renamed It"
    with pytest.raises(ApplyError, match="changed"):
        apply_proposal(crm, store, p)
    assert crm.calls == []


def test_note_is_appended_not_overwritten(tmp_path):
    a = acc("001A", "Bellhaven of Lima", "3115 N Cole St", "Lima", "OH", "45801", parent="001HV", parent_name="Harborview")
    a["note"] = "Existing rep note"
    store, crm, [p] = _setup(tmp_path, [a], [loc("l", "Bellhaven of Lima", "3115 N Cole St", "Lima", "OH", "45801")])
    apply_proposal(crm, store, p)
    note = crm.accounts["001A"]["note"]
    assert note.startswith("Existing rep note\n[bellhaven-sync") and crm.accounts["001A"]["parent_id"] == BH
