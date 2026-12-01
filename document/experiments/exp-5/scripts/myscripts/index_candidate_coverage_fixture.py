"""Adversarial, tiny graph for materialized-value tests; never generator input."""
import json


def literal(value):
    if value is None:
        return 'NULL'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    return json.dumps(value)


def comprehensive_fixture(*, overlapping_message_ids=True, null_study_year=True, duplicate_like_endpoints=True):
    commands = []

    def node(label, identifier, **properties):
        fields = {'id': identifier, **properties}
        commands.append('CREATE(:' + label + ' {' + ','.join(k + ':' + literal(v) for k, v in fields.items()) + '})')

    def edge(source_label, source, relation, target_label, target, **properties):
        props = ' {' + ','.join(k + ':' + literal(v) for k, v in properties.items()) + '}' if properties else ''
        commands.append('MATCH(a:' + source_label + ' {id:' + str(source) + '}),(b:' + target_label + ' {id:' + str(target) + '}) CREATE(a)-[:' + relation + props + ']->(b)')

    for person in range(1, 7):
        node('PERSON', person, firstName='P' + str(person))
    node('PLACE', 1001, name='CityA', type='city')
    node('PLACE', 1002, name='CityWithUnnamedCountry', type='city')
    node('PLACE', 2001, name='China', type='country')
    node('PLACE', 2002, name=None, type='country')
    edge('PLACE', 1001, 'ISPARTOF', 'PLACE', 2001)
    edge('PLACE', 1002, 'ISPARTOF', 'PLACE', 2002)
    for person in range(1, 6):
        edge('PERSON', person, 'ISLOCATEDIN', 'PLACE', 1001 if person <= 3 else 1002)
    for forum in (1, 2):
        node('FORUM', forum, title='Forum' + str(forum))
    for post, owner, forum in ((10, 2, 1), (11, 1, 1), (12, 4, 2)):
        node('POST', post, content='post', length=4)
        edge('POST', post, 'HASCREATOR', 'PERSON', owner)
        edge('FORUM', forum, 'CONTAINEROF', 'POST', post)
    overlap = 10 if overlapping_message_ids else 19
    for comment, owner, parent_label, parent in ((overlap, 2, 'POST', 11),
            (20, 1, 'POST', 10), (21, 2, 'COMMENT', 20), (22, 3, 'POST', 11), (23, 6, 'POST', 12)):
        node('COMMENT', comment, content='comment', length=7)
        edge('COMMENT', comment, 'HASCREATOR', 'PERSON', owner)
        edge('COMMENT', comment, 'REPLYOF', parent_label, parent)
    for a, b in ((1, 2), (2, 1), (1, 3), (3, 1), (4, 5), (5, 4)):
        edge('PERSON', a, 'KNOWS', 'PERSON', b)
    likes = [(1, 'POST', 10), (1, 'COMMENT', overlap), (2, 'POST', 11), (2, 'COMMENT', 20), (6, 'POST', 12)]
    if duplicate_like_endpoints:
        likes.insert(1, (1, 'POST', 10))
    for person, label, message in likes:
        edge('PERSON', person, 'LIKES', label, message)
    for tc in (1, 2):
        node('TAGCLASS', tc, name='Class' + str(tc))
    for tag, tc in ((1, 1), (2, 1), (3, 2)):
        node('TAG', tag, name='Tag' + str(tag))
        edge('TAG', tag, 'HASTYPE', 'TAGCLASS', tc)
    for label, message, tag in (('POST', 10, 1), ('POST', 10, 2), ('COMMENT', 20, 1),
            ('COMMENT', 20, 2), ('POST', 11, 2), ('COMMENT', overlap, 3), ('POST', 12, 1)):
        edge(label, message, 'HASTAG', 'TAG', tag)
    for organisation in (101, 102, 103):
        node('ORGANISATION', organisation, name='University' + str(organisation), type='university')
    for person, university, year in ((1, 101, 2010), (2, 101, 2012), (1, 102, 2006),
            (2, 102, 2007), (4, 103, None if null_study_year else 2004), (5, 103, 2005)):
        edge('PERSON', person, 'STUDYAT', 'ORGANISATION', university, classYear=year)
    checks = []

    def check(name, query):
        checks.append({'id': name, 'cypher': query, 'expected_rows': []})

    for label in ('COMMENT', 'POST'):
        check(label.lower() + '-unique-creator', 'MATCH(m:' + label + ') OPTIONAL MATCH(m)-[:HASCREATOR]->(p:PERSON) WITH m,count(p) AS n WHERE n<>1 RETURN m.id AS id,n AS n')
    check('comment-unique-parent', 'MATCH(m:COMMENT) OPTIONAL MATCH(m)-[:REPLYOF]->(p:COMMENT:POST) WITH m,count(p) AS n WHERE n<>1 RETURN m.id AS id,n AS n')
    check('comment-unique-root', 'MATCH(m:COMMENT) OPTIONAL MATCH(m)-[:REPLYOF*0..]->(p:POST) WITH m,count(p) AS n WHERE n<>1 RETURN m.id AS id,n AS n')
    check('post-unique-forum', 'MATCH(p:POST) OPTIONAL MATCH(f:FORUM)-[:CONTAINEROF]->(p) WITH p,count(f) AS n WHERE n<>1 RETURN p.id AS id,n AS n')
    check('knows-unique-endpoints', 'MATCH(a:PERSON)-[e:KNOWS]->(b:PERSON) WITH a,b,count(e) AS n WHERE n<>1 RETURN a.id AS sourceId,b.id AS targetId,n AS n')
    if not duplicate_like_endpoints:
        check('likes-unique-typed-endpoints', 'MATCH(a:PERSON)-[e:LIKES]->(m:COMMENT:POST) WITH a,m,count(e) AS n WHERE n<>1 RETURN a.id AS sourceId,label(m) AS targetLabel,m.id AS targetId,n AS n')
    check('person-at-most-one-location', 'MATCH(p:PERSON) OPTIONAL MATCH(p)-[:ISLOCATEDIN]->(c:PLACE) WITH p,count(c) AS n WHERE n>1 RETURN p.id AS id,n AS n')
    check('place-at-most-one-parent', 'MATCH(p:PLACE) OPTIONAL MATCH(p)-[:ISPARTOF]->(c:PLACE) WITH p,count(c) AS n WHERE n>1 RETURN p.id AS id,n AS n')
    for label in ('TAG', 'TAGCLASS'):
        check(label.lower() + '-unique-name', 'MATCH(n:' + label + ') WITH n.name AS name,count(n) AS n WHERE name IS NULL OR n<>1 RETURN name AS name,n AS n')
    observations = [
        {'id': 'stored-null-country-name', 'cypher': 'MATCH(p:PLACE {id:2002}) RETURN p.name AS value,p.name IS NULL AS isNull',
         'expected_rows': [[None, True]], 'meaning': 'Exercise a stored NULL independently of the default empty string'},
        {'id': 'duplicate-like-endpoints', 'cypher': 'MATCH(:PERSON {id:1})-[r:LIKES]->(:POST {id:10}) RETURN count(r) AS n',
         'expected_rows': [[2 if duplicate_like_endpoints else 1]], 'meaning': 'Observe actual parallel edge multiplicity, not just two CREATE commands'},
        {'id': 'typed-overlapping-message-id', 'cypher': 'MATCH(c:COMMENT {id:10}),(p:POST {id:10}) RETURN label(c) AS commentLabel,c.id AS commentId,label(p) AS postLabel,p.id AS postId',
         'expected_rows': [['COMMENT', 10, 'POST', 10]] if overlapping_message_ids else [],
         'meaning': 'Two typed graph identities can have the same numeric primary key'},
    ]
    if null_study_year:
        observations.append({'id': 'stored-null-study-year',
            'cypher': 'MATCH(:PERSON {id:4})-[r:STUDYAT]->(:ORGANISATION {id:103}) RETURN r.classYear AS value,r.classYear IS NULL AS isNull',
            'expected_rows': [[None, True]], 'meaning': 'Exercise a stored NULL year independently of zero'})
    return {'format': 'manual_candidate_value_fixture_v1', 'schema': 'full enumeration schema',
        'commands': commands, 'checks': checks, 'observations': observations,
        'features': {'both_knows_orientations': True, 'zero_interaction_knows': True,
            'interactions_without_knows': True, 'duplicate_like_witnesses': True,
            'duplicate_like_endpoints': duplicate_like_endpoints,
            'multiple_tags_of_one_class': True, 'multi_hop_reply': True,
            'missing_country_uses_default': True, 'present_country_name_is_null': True,
            'shared_and_unshared_universities': True,
            'overlapping_post_comment_numeric_id': overlapping_message_ids,
            'nullable_study_year': null_study_year},
        'scope': 'Synthetic tiny graph satisfying the listed structural constraints. Numeric message IDs are typed by label; NULL study years are not excluded by those constraints. This is not SF1 evidence.'}
