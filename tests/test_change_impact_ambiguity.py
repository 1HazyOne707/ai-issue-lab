"""Preserve ambiguous source location sets without crashing or claiming full identity."""
from pathlib import Path
import json
import pytest
from scripts import repository_index,module_graph,change_impact

def make_snapshot(path,revision):
    output=path.parent/f"{revision}.json"
    assert repository_index.main([str(path),"--repository-id","fixture/graph","--revision",revision,"--output",str(output)])==0
    return output

@pytest.mark.parametrize("graphs",[False,True])
def test_native_cli_same_named_symbols_keep_both_locations(tmp_path,graphs):
    for side,imported in (("before","oldlib"),("after","newlib")):
        d=tmp_path/side;d.mkdir()
        (d/"oldlib.py").write_text("def price():\n    return 1\n")
        (d/"newlib.py").write_text("def price():\n    return 2\n")
        (d/"cart.py").write_text(f"from {imported} import price\ndef total():\n    return price()\n")
    indexes=[make_snapshot(tmp_path/s,s) for s in ("before","after")]
    options=[]
    if graphs:
        for index,side in zip(indexes,("before","after")):
            graph=tmp_path/f"{side}-graph.json"
            assert module_graph.main([str(index),"--repository-id","fixture/graph","--revision",side,"--output",str(graph)])==0
            options.extend([f"--{side}-module-graph",str(graph)])
    out=tmp_path/"impact.json"
    assert change_impact.main([*(str(i) for i in indexes),"--repository-id","fixture/graph","--before-revision","before","--after-revision","after","--output",str(out),*options])==0
    result=json.loads(out.read_text()); matches=[x for x in result["symbol_changes"] if x.get("qualified_name")=="price"]
    assert len(matches)==1 and matches[0]["classification"]=="ambiguous_symbol_identity" and matches[0]["certainty"]=="unknown"
    for side in ("before","after"):
        assert [x["path"] for x in matches[0][side]]==["newlib.py","oldlib.py"]
    assert result["import_changes"]["added"] and result["import_changes"]["removed"]
    assert result["coverage"]["status"]=="partial"
    assert any(x["reason"]=="ambiguous_symbol_identity" for x in result["unknown_impact"])
    second=tmp_path/"impact2.json"
    assert change_impact.main([*(str(i) for i in indexes),"--repository-id","fixture/graph","--before-revision","before","--after-revision","after","--output",str(second),*options])==0
    assert out.read_bytes()==second.read_bytes()

def sym(name,path,fp="same"):
    return {"id":path+":"+name,"kind":"function","qualified_name":name,"name":name,
            "module":Path(path).stem,"path":path,"line":1,"end_line":2,
            "definition_fingerprint":fp,"signature_fingerprint":"sig"}

def report(before,after):
    def idx(rows,rev):
        return {"schema_version":"1.2","repository":{"id":"fixture/graph","revision":rev},
                "symbols":rows,"coverage":{"status":"complete"}}
    return change_impact.build_change_impact(idx(before,"b"),idx(after,"a"),repository_id="fixture/graph",before_revision="b",after_revision="a")

def test_ambiguous_rename_preserves_all_unmatched_candidates_and_order():
    before=[sym("old_y","z.py"),sym("old_x","a.py")]
    after=[sym("new_y","y.py"),sym("new_x","b.py")]
    a=report(before,after);b=report(list(reversed(before)),list(reversed(after)))
    assert a["symbol_changes"]==b["symbol_changes"]
    change=a["symbol_changes"][0]
    assert change["classification"]=="ambiguous_rename_or_relocation" and change["certainty"]=="unknown"
    assert [x["path"] for x in change["before"]]==["a.py","z.py"]
    assert [x["path"] for x in change["after"]]==["b.py","y.py"]
    assert a["coverage"]["status"]=="partial"

def test_duplicate_identity_one_side_empty_is_still_ambiguous():
    before=[sym("price","z.py"),sym("price","a.py")]
    result=report(before,[])
    change=result["symbol_changes"][0]
    assert change["classification"]=="ambiguous_symbol_identity" and change["after"]==[]
    assert [x["path"] for x in change["before"]]==["a.py","z.py"]
    assert result["coverage"]["status"]=="partial"

def test_unique_identity_keeps_original_classification_and_coverage():
    result=report([sym("one","a.py","old")],[sym("one","a.py","new")])
    assert result["symbol_changes"][0]["classification"]=="changed_symbol"
    assert result["symbol_changes"][0]["before"]["path"]=="a.py"
    assert result["coverage"]["status"]=="complete"
