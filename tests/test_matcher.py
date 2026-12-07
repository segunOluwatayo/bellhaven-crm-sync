from bellhaven_sync import normalize as N
from bellhaven_sync.matcher import build_proposals
from bellhaven_sync.store import Store

BH = "001BH"


def acc(aid, name, street, city, state, zip_, parent=BH, parent_name="Bellhaven Senior Living (Parent Account)",
        rev=0, ar=0, care="Assisted Living", status="Active", **kw):
    return {"account_id": aid, "name": name, "parent_id": parent, "parent_name": parent_name if parent else "",
            "billing_street": street, "billing_city": city, "billing_state": state, "billing_zip": zip_,
            "care_type": care, "status": status, "phone": kw.get("phone", ""), "lifetime_revenue": rev,
            "outstanding_ar": ar, "chow_current_account": kw.get("chow", ""), "duplicate_of_account": kw.get("dup", ""),
            "note": ""}


def loc(slug, name, street, city, state, zip_, care=("Assisted Living",), admin="", phone=""):
    return {"slug": slug, "url": f"https://x/communities/{slug}", "name": name, "street": street, "city": city,
            "state": state, "zip": zip_, "care_offerings": list(care), "administrator": admin, "phone": phone,
            "found_via": ["/communities"], "listed_in_directory": True}


PARENTS = [
    acc(BH, "Bellhaven Senior Living (Parent Account)", "", "", "", "", parent=""),
    acc("001CT", "Cedar Trail Communities (Parent Account)", "", "", "", "", parent=""),
    acc("001MS", "Millstone Health Partners (Parent Account)", "", "", "", "", parent=""),
]


def kinds(result, account_id=None, slug=None):
    return sorted(p["kind"] for p in result.proposals
                  if (account_id is None or p["account_id"] == account_id) and (slug is None or p["location_slug"] == slug))


def test_normalisation():
    assert N.norm_street("3313 Wilmington Pk") == N.norm_street("3313 Wilmington Pike")
    assert N.norm_street("1250 Northwest Franklin St") == N.norm_street("1250 NW Franklin Street")
    assert N.norm_street("199 Barks Road West") == N.norm_street("199 Barks Rd W")
    assert N.norm_name("Bellhaven Rehab and Nursing") == N.norm_name("Bellhaven Rehabilitation & Nursing")
    assert N.map_care_offerings(["Short-Term Rehabilitation & Nursing", "Memory Support"]) == ["Skilled Nursing", "Memory Care"]
    assert N.is_po_box("PO Box 517")


def test_confident_match_produces_nothing():
    r = build_proposals([loc("a", "Bellhaven of Goshen", "1610 College Ave", "Goshen", "IN", "46526")],
                        PARENTS + [acc("001A", "Bellhaven of Goshen", "1610 College Avenue", "Goshen", "IN", "46526")],
                        [], BH, today="2026-12-07")
    assert r.proposals == []
    assert r.location_status[0]["classification"] == "confident_match"


def test_rebrand_same_address_is_rename():
    r = build_proposals([loc("a", "Bellhaven of Chagrin Falls", "150 River St", "Chagrin Falls", "OH", "44022")],
                        PARENTS + [acc("001A", "Riverbend Manor Care Center", "150 River St", "Chagrin Falls", "OH", "44022")],
                        [], BH)
    assert kinds(r) == ["update_fields"]
    assert r.proposals[0]["changes"] == {"name": "Bellhaven of Chagrin Falls"}


def test_same_name_other_state_is_not_a_match():
    r = build_proposals([loc("a", "Amberly Manor", "4390 Darrow Rd", "Hudson", "OH", "44236")],
                        PARENTS + [acc("001A", "Amberly Manor", "918 S Nevada Ave", "Colorado Springs", "CO", "80903",
                                       parent="001JP", parent_name="Juniper")],
                        [], BH)
    assert kinds(r) == ["create_account"]
    assert any("collision" in n for n in r.proposals[0]["evidence"]["notes"])


def test_reparent_when_no_billing_lock():
    for rev, ar in [(0, 0), (47000, 0), (0, 500)]:
        r = build_proposals([loc("a", "Bellhaven of Zanesville", "2680 Maple Ave", "Zanesville", "OH", "43701")],
                            PARENTS + [acc("001A", "Bellhaven of Zanesville", "2680 Maple Avenue", "Zanesville", "OH", "43701",
                                           parent="001CT", parent_name="Cedar Trail", rev=rev, ar=ar)],
                            [], BH)
        assert kinds(r) == ["reparent"], (rev, ar)


def test_chow_when_revenue_and_ar():
    r = build_proposals([loc("a", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883")],
                        PARENTS + [acc("001A", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883",
                                       parent="001CT", parent_name="Cedar Trail", rev=84000, ar=12400)],
                        [], BH)
    assert kinds(r) == ["chow"]
    p = r.proposals[0]
    assert p["create"]["parent_id"] == BH and p["create"]["name"] == "Bellhaven of Tiffin"
    assert p["note_append"] == ""  # old account is left exactly as is


def test_duplicates_pick_survivor_by_billing_then_parent():
    accounts = PARENTS + [
        acc("001A", "Monroe Gardens Care Center", "750 Stewart Rd", "Monroe", "MI", "48162", parent="001HV", parent_name="Harborview"),
        acc("001B", "Bellhaven Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162"),
        acc("001C", "Cedar Trail of Monroe", "750 Stewart Road", "Monroe", "MI", "48162", parent="001CT", parent_name="Cedar Trail"),
    ]
    r = build_proposals([loc("a", "Bellhaven Gardens of Monroe", "750 Stewart Rd", "Monroe", "MI", "48162")], accounts, [], BH)
    assert r.location_status[0]["survivor_id"] == "001B"
    dups = [p for p in r.proposals if p["kind"] == "mark_duplicate"]
    assert sorted(p["account_id"] for p in dups) == ["001A", "001C"]
    assert all(p["changes"] == {"duplicate_of_account": "001B", "status": "Inactive"} for p in dups)


def test_admin_contact_breaks_duplicate_tie():
    accounts = PARENTS + [acc("001A", "Bellhaven of Owosso", "1120 West Main Street", "Owosso", "MI", "48867"),
                          acc("001B", "Bellhaven of Owosso", "1120 W Main St", "Owosso", "MI", "48867")]
    contacts = [{"account_id": "001A", "name": "Gloria Lambert", "is_active": True}]
    r = build_proposals([loc("a", "Bellhaven of Owosso", "1120 W Main St", "Owosso", "MI", "48867", admin="Gloria Lambert")],
                        accounts, contacts, BH)
    assert r.location_status[0]["survivor_id"] == "001A"


def test_departed_with_successor_and_billing_lock_sets_chow_pointer():
    accounts = PARENTS + [
        acc("001A", "Bellhaven of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", rev=130000, ar=5200),
        acc("001B", "Millstone Care of Sandusky", "2715 Columbus Ave", "Sandusky", "OH", "44870", parent="001MS", parent_name="Millstone"),
    ]
    r = build_proposals([], accounts, [], BH)
    assert [(p["kind"], p["changes"]) for p in r.proposals] == [("departed", {"chow_current_account": "001B"})]


def test_departed_without_successor_is_flagged_for_review():
    accounts = PARENTS + [acc("001A", "Bellhaven of Coldwater", "90 N Michigan Ave", "Coldwater", "MI", "49036")]
    r = build_proposals([], accounts, [], BH)
    assert r.proposals[0]["changes"] == {"status": "Needs Review"}


def test_resolved_accounts_are_ignored_on_rerun():
    """After CHOW/duplicate writes land, the next run must produce nothing new for them."""
    accounts = PARENTS + [
        acc("001OLD", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883", parent="001CT",
            parent_name="Cedar Trail", rev=84000, ar=12400, chow="001NEW"),
        acc("001NEW", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883"),
        acc("001DUP", "Tiffin Care", "45 St Lawrence Drive", "Tiffin", "OH", "44883", status="Inactive", dup="001NEW"),
    ]
    r = build_proposals([loc("a", "Bellhaven of Tiffin", "45 St Lawrence Dr", "Tiffin", "OH", "44883",
                             care=("Short-Term Rehabilitation & Nursing",))], accounts, [], BH)
    assert kinds(r) == ["update_fields"] and r.proposals[0]["changes"] == {"care_type": "Skilled Nursing"}


def test_store_never_reproposes_decided_items(tmp_path):
    store = Store(tmp_path / "s.db")
    accounts = PARENTS + [acc("001A", "Old Name", "150 River St", "Chagrin Falls", "OH", "44022")]
    locs = [loc("a", "Bellhaven of Chagrin Falls", "150 River St", "Chagrin Falls", "OH", "44022")]
    r1 = build_proposals(locs, accounts, [], BH, today="2026-12-07")
    assert store.upsert_proposals(1, r1.proposals)["new"] == 1
    store.set_status(r1.proposals[0]["fingerprint"], "rejected", reviewer="t")
    r2 = build_proposals(locs, accounts, [], BH, today="2026-12-08")  # next day, same facts
    counts = store.upsert_proposals(2, r2.proposals)
    assert counts == {"new": 0, "refreshed": 0, "skipped_already_decided": 1, "superseded": 0}
    assert store.counts() == {"rejected": 1}


def test_store_supersedes_pending_items_that_disappear(tmp_path):
    store = Store(tmp_path / "s.db")
    accounts = PARENTS + [acc("001A", "Old Name", "150 River St", "Chagrin Falls", "OH", "44022")]
    locs = [loc("a", "Bellhaven of Chagrin Falls", "150 River St", "Chagrin Falls", "OH", "44022")]
    store.upsert_proposals(1, build_proposals(locs, accounts, [], BH).proposals)
    accounts[-1]["name"] = "Bellhaven of Chagrin Falls"  # someone fixed it by hand
    counts = store.upsert_proposals(2, build_proposals(locs, accounts, [], BH).proposals)
    assert counts["superseded"] == 1 and store.counts() == {"superseded": 1}
