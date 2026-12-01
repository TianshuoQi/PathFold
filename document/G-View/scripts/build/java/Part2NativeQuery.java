package main;

import java.util.*;
import java.util.stream.Stream;
import org.neo4j.graphdb.Result;
import org.neo4j.graphdb.Transaction;
import org.neo4j.procedure.*;

/**
 * Native in-process G-View query execution.
 *
 * Upstream G-View (Main.processUseViewRecord) keeps table-view records in the
 * JVM and hands the Java list to the embedded Neo4j as the $records parameter
 * of an UNWIND query. This procedure does the same for the Part2 query texts:
 * each view named in `views` is bound to its in-memory record list, the query
 * runs in a fresh embedded transaction, and the timer covers execution plus
 * full result consumption. Nothing is serialized to or from a client.
 */
public final class Part2NativeQuery {
    public static final class Out {
        public double seconds;
        public List<Object> rows;
        public long viewRows;
        Out(double seconds, List<Object> rows, long viewRows) {
            this.seconds = seconds; this.rows = rows; this.viewRows = viewRows;
        }
    }

    /** Weighted views live as Map<KNOWS id, weight>; the list form is cached per map instance. */
    private static final Map<String, Object[]> weightLists = new HashMap<>();

    private static List<List<Object>> weightList(String view) {
        var map = Part2WeightedViews.views.get(view);
        if (map == null) throw new IllegalStateException("Weighted view is not ready: " + view);
        synchronized (weightLists) {
            Object[] cached = weightLists.get(view);
            if (cached != null && cached[0] == map) {
                @SuppressWarnings("unchecked") var list = (List<List<Object>>) cached[1];
                return list;
            }
            List<List<Object>> list = new ArrayList<>(map.size());
            for (var e : map.entrySet()) list.add(List.of(e.getKey(), e.getValue()));
            weightLists.put(view, new Object[]{map, list});
            return list;
        }
    }

    @Procedure(name = "gview.nativeQuery", mode = Mode.READ)
    public Stream<Out> run(@Name("query") String query,
                           @Name("params") Map<String, Object> params,
                           @Name("views") List<String> views) {
        Map<String, Object> bound = new HashMap<>(params);
        long viewRows = 0;
        for (String view : views) {
            if (view == null || !view.matches("V[A-Z0-9_]+"))
                throw new IllegalArgumentException("Invalid view: " + view);
            List<?> rows;
            if (Part2TableViews.views.containsKey(view)) {
                rows = Part2TableViews.views.get(view);
            } else if (view.endsWith("_WEIGHT")) {
                rows = weightList(view);
            } else {
                Object records = Main.recordTable.get(view);
                if (!(records instanceof FrozenIntegerRecords.Snapshot))
                    throw new IllegalStateException("View is not ready: " + view);
                rows = (List<?>) records;   // the same Java list upstream passes as $records
            }
            bound.put(view, rows);
            viewRows += rows.size();
        }
        List<Object> out = new ArrayList<>();
        long started = System.nanoTime();
        try (Transaction tx = Neo4jGraphConnector.db.beginTx();
             Result result = tx.execute(query, bound)) {
            List<String> columns = result.columns();
            while (result.hasNext()) {
                Map<String, Object> row = result.next();
                List<Object> values = new ArrayList<>(columns.size());
                for (String column : columns) values.add(row.get(column));
                out.add(values);
            }
            tx.commit();
        }
        double seconds = (System.nanoTime() - started) / 1e9;
        return Stream.of(new Out(seconds, out, viewRows));
    }
}
