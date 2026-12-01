package main;

import java.util.*;

/**
 * Exact numeric G-View table views.
 *
 * Upstream G-View stores view records as integer tuples (FrozenIntegerRecords), which holds
 * element ids and counts but not the floating-point sums several Exp-1 indexes store
 * (TPC-H revenues, FinBench amounts). As Part2WeightedViews does for the BI15/19/20 KNOWS
 * weights, a table view keeps the rows of one Cypher query over the base graph in the JVM.
 * Every column must be numeric: element ids and counts stay Long, sums stay Double, exactly
 * as the Neo4j+ index stores them. Queries read the rows through gview.nativeQuery as $NAME,
 * the same way they read integer record views; there is no keyed access.
 */
public final class Part2TableViews {
    static final Map<String, List<List<Object>>> views = new HashMap<>();

    static synchronized int replace(String name, String query) {
        if (name == null || !name.matches("V[A-Z0-9_]+"))
            throw new IllegalArgumentException("Invalid table view: " + name);
        List<List<Object>> rows = new ArrayList<>();
        try (var tx = Neo4jGraphConnector.db.beginTx();
             var result = tx.execute("CYPHER runtime=slotted " + query)) {
            List<String> columns = result.columns();
            while (result.hasNext()) {
                var row = result.next();
                List<Object> values = new ArrayList<>(columns.size());
                for (String column : columns) {
                    Object value = row.get(column);
                    if (!(value instanceof Long || value instanceof Double))
                        throw new IllegalStateException("Non-numeric value in table view " + name + "." + column + ": " + value);
                    values.add(value);
                }
                rows.add(Collections.unmodifiableList(values));
            }
        }
        views.put(name, Collections.unmodifiableList(rows));
        return rows.size();
    }

    static Map<String, Object> prepare(Map<String, String> queries) {
        Map<String, Object> inventory = new LinkedHashMap<>();
        for (var definition : queries.entrySet()) {
            long started = System.nanoTime();
            int count = replace(definition.getKey(), definition.getValue());
            inventory.put(definition.getKey(), Map.of("rows", count, "status", "BUILT", "kind", "table",
                    "seconds", (System.nanoTime() - started) / 1e9));
        }
        return inventory;
    }
}
