"""The shared change cache: a refresh fetches in full only what moved."""

from types import SimpleNamespace

from gerrit_dashboard.change_cache import MAX_AGE_SECONDS, ChangeCache
from gerrit_dashboard.config import Config
from gerrit_dashboard.fetcher import GerritFetcher
from gerrit_dashboard.store import user_store


class TestCache:
    def test_hit_only_for_the_same_meta_rev_id(self, tmp_path):
        c = ChangeCache(tmp_path)
        c.put({"_number": 1, "meta_rev_id": "a", "subject": "x"}, now=1000)
        assert c.get(1, "a", now=1001)["subject"] == "x"
        assert c.get(1, "b", now=1001) is None          # moved
        assert c.get(2, "a", now=1001) is None          # never seen
        assert c.get(1, None, now=1001) is None         # list without meta_rev_id

    def test_old_entries_are_fetched_again(self, tmp_path):
        c = ChangeCache(tmp_path)
        c.put({"_number": 1, "meta_rev_id": "a"}, now=1000)
        assert c.get(1, "a", now=1000 + MAX_AGE_SECONDS + 1) is None

    def test_prune_drops_what_nobody_asked_for(self, tmp_path):
        c = ChangeCache(tmp_path)
        c.put({"_number": 1, "meta_rev_id": "a"}, now=1000)
        assert c.prune(now=1000 + 31 * 86400) == 1


class TestDetails:
    def _fetcher(self, tmp_path):
        cfg = Config()
        cfg.data_dir = tmp_path
        f = GerritFetcher(cfg, user_store(tmp_path, "me"), target="me")
        calls = []

        def get(path):
            calls.append(path)
            n = int(path.split("/")[2].split("?")[0])
            return {"_number": n, "meta_rev_id": f"m{n}-{len(calls)}", "subject": f"change {n}"}

        f._client = lambda: SimpleNamespace(rest=SimpleNamespace(get=get), username="me")
        return f, calls

    def test_second_refresh_fetches_only_what_moved(self, tmp_path):
        f, calls = self._fetcher(tmp_path)
        listed = [{"_number": 1, "meta_rev_id": None}, {"_number": 2, "meta_rev_id": None}]
        first = f.details(listed)
        assert set(first) == {1, 2} and len(calls) == 2
        # list again: 1 unchanged, 2 moved
        listed = [{"_number": 1, "meta_rev_id": first[1]["meta_rev_id"]},
                  {"_number": 2, "meta_rev_id": "moved"}]
        calls.clear()
        again = f.details(listed)
        assert [c.split("?")[0] for c in calls] == ["/changes/2"]
        assert again[1] == first[1]
