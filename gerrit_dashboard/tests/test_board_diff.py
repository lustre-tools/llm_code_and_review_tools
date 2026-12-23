"""Sending only the blocks of a board page that changed."""

import pytest

from gerrit_dashboard.board_diff import annotate, block_key, diff, parse

PAGE = """<main>
<!--b:kpis--><div class="kpis">3</div><!--/b:kpis-->
<!--b:pane:mine--><section>
  <!--b:g:mine-a--><details class="grp"><summary>A (2)</summary>
    <!--b:mine-a:1--><details class="row">one <span data-gd-age>3h</span></details><!--/b:mine-a:1-->
    <!--b:mine-a:2--><details class="row">two</details><!--/b:mine-a:2-->
  </details><!--/b:g:mine-a-->
</section><!--/b:pane:mine-->
</main>"""


def have(roots):
    out = {}

    def walk(bs):
        for b in bs:
            out[b.key] = (b.s, b.f)
            walk(b.children)

    walk(roots)
    return out


class TestParse:
    def test_tree_and_skeletons(self):
        roots = parse(PAGE)
        assert [b.key for b in roots] == ["kpis", "pane:mine"]
        grp = roots[1].children[0]
        assert [c.key for c in grp.children] == ["mine-a:1", "mine-a:2"]
        assert "<!--ref:mine-a:1-->" in grp.skeleton and "one" not in grp.skeleton

    def test_unbalanced_is_an_error(self):
        with pytest.raises(ValueError):
            parse("<!--b:a--><div><!--b:b--></div><!--/b:a-->")

    def test_ages_do_not_change_a_fingerprint(self):
        later = PAGE.replace("3h", "5h")
        assert parse(PAGE)[1].f == parse(later)[1].f

    def test_annotate_carries_the_fingerprints(self):
        roots = parse(PAGE)
        out = annotate(PAGE, roots)
        assert f"<!--b:kpis s={roots[0].s} f={roots[0].f}-->" in out
        assert out.count("<!--/b:") == PAGE.count("<!--/b:")

    def test_keys_are_safe_in_comments(self):
        assert block_key("mine-tag-a--b (x)") == "mine-tag-a-b-x"


class TestDiff:
    def test_nothing_changed_sends_keys_only(self):
        roots = parse(PAGE)
        assert diff(roots, have(roots)) == [{"k": "kpis", "f": roots[0].f}, {"k": "pane:mine", "f": roots[1].f}]

    def test_one_row_changed_sends_that_row(self):
        old = parse(PAGE)
        new = parse(PAGE.replace("two", "two, now +1"))
        out = diff(new, have(old))
        pane = out[1]
        assert "h" not in pane                         # the section itself: keep it
        grp = pane["c"][0]
        assert "h" not in grp                          # the group: keep it
        one, two = grp["c"]
        assert one == {"k": "mine-a:1", "f": old[1].children[0].children[0].f}   # unchanged: key only
        assert "two, now +1" in two["h"]               # the changed row, and only it

    def test_a_new_row_changes_its_group_skeleton(self):
        old = parse(PAGE)
        page = PAGE.replace("<!--/b:mine-a:2-->",
                            '<!--/b:mine-a:2-->\n    <!--b:mine-a:3--><details class="row">three</details><!--/b:mine-a:3-->')
        page = page.replace("A (2)", "A (3)")
        grp = diff(parse(page), have(old))[1]["c"][0]
        assert "<!--ref:mine-a:3-->" in grp["h"]       # the group's new skeleton
        assert [c["k"] for c in grp["c"]] == ["mine-a:1", "mine-a:2", "mine-a:3"]
        assert "h" not in grp["c"][0] and "three" in grp["c"][2]["h"]


def test_the_same_row_in_two_places_is_two_blocks():
    """Identical HTML under two keys: having one is not having the other."""
    page = ("<!--b:a:1--><details class=\"row\">x</details><!--/b:a:1-->"
            "<!--b:b:1--><details class=\"row\">x</details><!--/b:b:1-->")
    roots = parse(page)
    got = have(roots)
    got["b:1"] = ("old", "old")                       # the browser's b:1 is outdated
    out = diff(roots, got)
    assert out[0] == {"k": "a:1", "f": roots[0].f}
    assert out[1]["h"] == roots[1].skeleton
