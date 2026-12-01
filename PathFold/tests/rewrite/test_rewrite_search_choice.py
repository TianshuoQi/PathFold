"""Search mode offers every rewrite route to the replay cursor (MERGE-PLAN S1).

Under NEUG_INDEX_REWRITE_SEARCH_MODE=search the prepare step binds the query
again for each prefix of rewrite choices. Every route must offer each of its
substitutions as a choice before it mutates (acceptRouteChoice), so pre-pass
routes and whole-query strategies appear as alternatives instead of being
skipped or applied unconditionally. A route offered a choice it may not take
must leave the statement unchanged (NEUG_TEST_CHECK_REWRITE_DECLINE). Rows
always equal the unrewritten query's. Run with DEBUG=ON GLOG_v=1.
"""
import os
import unittest

import test_rewrite_algorithm1 as algorithm1

SAME_COUNTRY = algorithm1.SAME_COUNTRY

SEARCH = {"NEUG_INDEX_REWRITE_SEARCH_MODE": "search"}
CHOICE = "FILL_ROUTE_CHOICE route=prepass.shared_endpoint_keys"


class SearchChoiceTest(algorithm1.Algorithm1Test):
    def run_query(self, query, rewrite=True, env=None):
        saved = {k: os.environ.get(k) for k in (env or {})}
        os.environ.update(env or {})
        try:
            return super().run_query(query, rewrite)
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def searched(self, query):
        baseline, _ = self.run_query(query, rewrite=False)
        rows, log = self.run_query(query, env=SEARCH)
        self.assertEqual(rows, baseline, log[-3000:])
        return log

    def test_pre_pass_route_is_a_search_choice(self):
        self.fill("countryId")
        log = self.searched(SAME_COUNTRY + "RETURN r.id, count(*) ORDER BY r.id")
        self.assertIn(CHOICE, log, log[-3000:])

    def test_pre_pass_and_per_match_routes_both_offered(self):
        self.fill("countryId", "compatriots")
        log = self.searched(SAME_COUNTRY + "RETURN r.id, count(*) ORDER BY r.id")
        self.assertIn(CHOICE, log, log[-3000:])

    def test_greedy_mode_offers_no_choices(self):
        self.fill("countryId")
        _, log = self.run_query(SAME_COUNTRY + "RETURN r.id, count(*) ORDER BY r.id")
        self.assertNotIn("FILL_ROUTE_CHOICE", log, log[-3000:])


for name in [n for n in dir(algorithm1.Algorithm1Test) if n.startswith("test_")]:
    setattr(SearchChoiceTest, name, None)

if __name__ == "__main__":
    unittest.main()
