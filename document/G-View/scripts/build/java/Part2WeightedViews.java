package main;

import java.util.*;
import org.neo4j.procedure.*;

/** Exact double-valued G-View table records, keyed by the physical KNOWS id. */
public final class Part2WeightedViews {
    static final Map<String,Map<Long,Double>> views = new HashMap<>();

    public static final class WeightRow {
        public List<Object> values;
        WeightRow(long knows, double weight) { values=List.of(knows,weight); }
    }

    @Procedure(name="gview.exportWeights", mode=Mode.READ)
    public java.util.stream.Stream<WeightRow> export(@Name("view") String view) {
        if (view==null || !view.matches("VBI(15|19|20)_WEIGHT"))
            throw new IllegalArgumentException("Invalid weighted view: "+view);
        var rows=views.get(view);
        if (rows==null) throw new IllegalStateException("Weighted view is not ready: "+view);
        return rows.entrySet().stream().map(row -> new WeightRow(row.getKey(),row.getValue()));
    }

    static Map<String,Object> prepare(Map<String,String> queries) {
        if (!views.isEmpty()) throw new IllegalStateException("Weighted views already prepared");
        Map<String,Object> inventory=new LinkedHashMap<>();
        for (var definition:queries.entrySet()) {
            int count=replace(definition.getKey(),definition.getValue());
            inventory.put(definition.getKey(),Map.of("rows",count,"status","PASS"));
        }
        return inventory;
    }

    static int replace(String name,String query) {
            Map<Long,Double> rows=new HashMap<>();
            try (var tx=Neo4jGraphConnector.db.beginTx();
                 var result=tx.execute("CYPHER runtime=slotted "+query)) {
                if (!result.columns().equals(List.of("knows","weight")))
                    throw new IllegalArgumentException("Expected knows,weight columns: "+name);
                while (result.hasNext()) {
                    var row=result.next();
                    long key=((Number)row.get("knows")).longValue();
                    double weight=((Number)row.get("weight")).doubleValue();
                    if (!Double.isFinite(weight) || weight<=0 || rows.putIfAbsent(key,weight)!=null)
                        throw new IllegalStateException("Invalid or duplicate weight for KNOWS "+key);
                }
            }
            views.put(name,Map.copyOf(rows));
            return rows.size();
    }

    @UserFunction(name="gview.weight")
    @Description("Read an exact precomputed edge weight from a G-View table view")
    public Double weight(@Name("view") String view,@Name("knowsId") Long knowsId) {
        var rows=views.get(view);
        if (rows==null) throw new IllegalArgumentException("Unprepared weighted G-View: "+view);
        return knowsId==null ? null : rows.get(knowsId);
    }
}
