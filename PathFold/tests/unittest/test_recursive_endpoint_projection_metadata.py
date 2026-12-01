"""Composite recursive FILL sources are checked through metadata planning only."""
import unittest

from tests.unittest import test_production_rewrite_probe as probe_tests


def schema():
    vertices = [dict(type_id=i, type_name=name, primary_keys=['id'], properties=[
        dict(property_id=0, property_name='id',
             property_type=dict(primitive_type='DT_SIGNED_INT64'))])
        for i, name in enumerate(('Forum', 'Post', 'Comment', 'Tag'))]
    edges = []
    definitions = [
        ('Contains', [('Forum', 'Post')]),
        ('Reply', [('Comment', 'Post'), ('Comment', 'Comment')]),
        ('ReplyOther', [('Comment', 'Post'), ('Comment', 'Comment')]),
        ('HasTag', [('Post', 'Tag'), ('Comment', 'Tag')]),
        ('ForumComment', [('Forum', 'Comment')]),
        ('ForumPost', [('Forum', 'Post')]),
        ('CommentForum', [('Comment', 'Forum')]),
        ('PostForum', [('Post', 'Forum')]),
    ]
    for i, (name, pairs) in enumerate(definitions):
        edges.append(dict(type_id=i, type_name=name, properties=[],
            vertex_type_pair_relations=[dict(source_vertex=a, destination_vertex=b,
                                             relation='MANY_TO_MANY') for a, b in pairs]))
    return dict(schema=dict(vertex_types=vertices, edge_types=edges))


def candidate(*, distinct=True, reverse=False, branches=('Comment', 'Post'),
              bounds='0..3', semantics='', branch_bounds=None, edge_type='Reply'):
    fills, relations = [], []
    for label in branches:
        table = label + 'Forum' if reverse else 'Forum' + label
        first, second = ('message', 'forum') if reverse else ('forum', 'message')
        local_bounds = (branch_bounds or {}).get(label, bounds)
        fills.append(f'FILL {table}() FROM ('
            'MATCH (forum:Forum)-[:Contains]->(post:Post), '
            f'(message:Comment:Post)-[path:{edge_type}*{semantics} {local_bounds}]->(post) '
            'WITH ' + ('DISTINCT ' if distinct else '') + 'forum, message '
            f"WHERE label(forum) = 'Forum' AND label(message) = '{label}' "
            f'RETURN {first}, {second})')
        relations.append(table)
    return dict(id='recursive-endpoints', fills=fills, relations=relations)


def query(*, bounds='0..3', semantics='', edge_type='Reply', undirected=False,
          inner_filter='', tail='RETURN count(DISTINCT message) AS count'):
    arrow = '-' if undirected else '->'
    return ('MATCH (forum:Forum)-[:Contains]->(post:Post), '
            f'(message:Comment:Post)-[path:{edge_type}*{semantics} {bounds}' +
            (' (step, intermediate | WHERE ' + inner_filter + ')' if inner_filter else '') +
            f']{arrow}(post) ' + tail)


def optional_query(*, prefix='MATCH (forum:Forum),(tag:Tag) ',
                   predicate='', projection='tag.id,count(DISTINCT message) AS count'):
    return (prefix + 'OPTIONAL MATCH (forum)-[:Contains]->(post:Post), '
            '(message:Comment:Post)-[path:Reply*0..3]->(post), '
            '(message)-[:HasTag]->(tag) ' + predicate + ' RETURN ' + projection)


@unittest.skipUnless(probe_tests.PROBE.is_file(), 'build check_index_rewrites first')
class RecursiveEndpointProjectionMetadataTests(unittest.TestCase):
    run_probe = probe_tests.ProductionRewriteProbeTests.run_probe

    def check(self, index, original):
        result, report = self.run_probe([index], [dict(id='original', cypher=original)],
                                        declared_schema=schema())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report['candidates'][0]['registered'], report)
        row = report['queries'][0]
        self.assertTrue(row['planned'], row)
        self.assertEqual(row['columns'], row['baseline_columns'])
        return row

    def test_bag_and_distinct_sources_keep_both_zero_hop_endpoint_partitions(self):
        for distinct in (False, True):
            for reverse in (False, True):
                with self.subTest(distinct=distinct, reverse=reverse):
                    row = self.check(candidate(distinct=distinct, reverse=reverse), query())
                    self.assertTrue(row['automatic_rewrite_success'], row)
                    expected = {'CommentForum', 'PostForum'} if reverse else {'ForumComment', 'ForumPost'}
                    self.assertEqual(expected, {read['table'] for read in row['introduced_reads']})

    def test_external_relationship_survives_after_recursive_replacement(self):
        row = self.check(candidate(), query(tail=
            'MATCH (message)-[:HasTag]->(tag:Tag) RETURN tag.id,count(DISTINCT message) AS count'))
        self.assertTrue(row['automatic_rewrite_success'], row)
        self.assertTrue(any(read['table'].startswith('HasTag') for read in row['semantic_reads']))

    def test_bounds_direction_and_path_domain_must_match_exactly(self):
        for original in (query(bounds='1..3'), query(bounds='0..2'), query(bounds='0..'),
                         query(undirected=True), query(edge_type='Reply|ReplyOther')):
            with self.subTest(query=original):
                row = self.check(candidate(), original)
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_all_family_members_need_the_same_recursive_contract(self):
        for index in (candidate(branches=('Comment',)),
                      candidate(branch_bounds={'Post': '0..2'})):
            with self.subTest(index=index):
                row = self.check(index, query())
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_path_semantics_are_proved_and_cannot_be_interchanged(self):
        for semantics in ('TRAIL', 'ACYCLIC'):
            with self.subTest(semantics=semantics):
                row = self.check(candidate(semantics=semantics), query(semantics=semantics))
                self.assertTrue(row['automatic_rewrite_success'], row)
                row = self.check(candidate(semantics=semantics), query())
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_path_predicate_hidden_post_or_path_identity_prevents_replacement(self):
        for original in (
            query(inner_filter='intermediate.id > 0'),
            query(tail='WHERE post.id > 0 RETURN count(DISTINCT message) AS count'),
            query(tail='RETURN count(DISTINCT path) AS count'),
            query(tail='RETURN DISTINCT id(post)'),
        ):
            with self.subTest(query=original):
                row = self.check(candidate(), original)
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_recursive_bag_source_still_requires_a_duplicate_insensitive_consumer(self):
        for tail in ('RETURN count(*) AS count', 'RETURN message.id',
                     'WITH message LIMIT 1 RETURN count(DISTINCT message) AS count'):
            with self.subTest(tail=tail):
                row = self.check(candidate(distinct=False), query(tail=tail))
                self.assertFalse(row['automatic_rewrite_success'], row)

    def test_deterministic_projection_before_distinct_preserves_the_endpoint_set(self):
        row = self.check(candidate(distinct=False), query(
            tail='WITH message RETURN count(DISTINCT message) AS count'))
        self.assertTrue(row['automatic_rewrite_success'], row)

    def test_hidden_post_bound_by_previous_part_is_not_discarded(self):
        original = 'MATCH (post:Post) WHERE post.id > 0 WITH post ' + query()
        row = self.check(candidate(), original)
        self.assertFalse(row['automatic_rewrite_success'], row)

    def test_optional_fresh_endpoint_preserves_the_whole_optional_join(self):
        for reverse in (False, True):
            with self.subTest(reverse=reverse):
                row = self.check(candidate(reverse=reverse), optional_query())
                self.assertTrue(row['automatic_rewrite_success'], row)
                expected = {'CommentForum', 'PostForum'} if reverse else {'ForumComment', 'ForumPost'}
                self.assertEqual(expected, {read['table'] for read in row['introduced_reads']})
                self.assertTrue(any(read['table'].startswith('HasTag')
                                    for read in row['semantic_reads']))
                self.assertNotIn('Contains', {read['table'] for read in row['semantic_reads']})

    def test_optional_endpoint_filter_and_global_distinct_count_remain_online(self):
        for original in (optional_query(predicate='WHERE message.id > 0'),
                         optional_query(projection='count(DISTINCT message) AS count')):
            with self.subTest(query=original):
                row = self.check(candidate(), original)
                self.assertTrue(row['automatic_rewrite_success'], row)

    def test_optional_requires_a_fresh_counted_endpoint_and_set_source(self):
        scenarios = (
            (candidate(), optional_query(prefix='MATCH (forum:Forum),(tag:Tag),'
                                                '(message:Comment:Post) ')),
            (candidate(), optional_query(projection='tag.id,count(DISTINCT forum) AS count')),
            (candidate(), optional_query(projection='tag.id,count(DISTINCT message.id) AS count')),
            (candidate(distinct=False), optional_query()),
        )
        for index, original in scenarios:
            with self.subTest(query=original, index=index):
                self.assertFalse(self.check(index, original)['automatic_rewrite_success'])

    def test_optional_hidden_filter_or_prebound_hidden_node_prevents_replacement(self):
        for original in (
            optional_query(predicate='WHERE id(post) > 0'),
            optional_query(prefix='MATCH (forum:Forum),(tag:Tag),(post:Post) '),
            optional_query(prefix='MATCH (post:Post) WHERE post.id > 0 WITH post '
                                  'MATCH (forum:Forum),(tag:Tag) '),
        ):
            with self.subTest(query=original):
                self.assertFalse(self.check(candidate(), original)['automatic_rewrite_success'])

    def test_optional_bag_counts_cannot_consume_an_endpoint_set(self):
        for projection in ('tag.id,count(*) AS count',
                           'tag.id,count(message) AS count',
                           'tag.id,count(DISTINCT message) AS count,count(*) AS rows'):
            with self.subTest(projection=projection):
                self.assertFalse(self.check(candidate(), optional_query(projection=projection))
                                 ['automatic_rewrite_success'])


if __name__ == '__main__':
    unittest.main()
