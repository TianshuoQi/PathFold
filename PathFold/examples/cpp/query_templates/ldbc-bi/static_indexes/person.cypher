FILL PERSON(countryName) FROM (MATCH (person:PERSON)-[:ISLOCATEDIN]->(:PLACE)-[:ISPARTOF]->(country:PLACE) RETURN person.id, country.name);
FILL PERSON(likeCount) FROM (MATCH (person2:PERSON)<-[:HASCREATOR]-(message2:COMMENT:POST)<-[:LIKES]-(person3:PERSON) RETURN person2.id, count(person3));
