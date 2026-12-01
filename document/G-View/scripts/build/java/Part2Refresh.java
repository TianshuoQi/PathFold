package main;

import java.nio.file.*;
import java.util.*;
import java.util.stream.Stream;
import org.neo4j.procedure.*;

/** Rebuild one parameter-dependent G-View outside query timing. */
public final class Part2Refresh {
    @Procedure(name="gview.refresh",mode=Mode.READ)
    public Stream<GViewBoltBridge.Row> refresh(@Name("definition") Map<String,Object> definition)
            throws Exception {
        synchronized(GViewBoltBridge.class) {
            String name=(String)definition.get("name");
            String kind=(String)definition.get("kind");
            boolean sourceAuditDeferred=Boolean.TRUE.equals(definition.get("source_audit_deferred"));
            long started=System.nanoTime();
            GViewBoltBridge.ready=0;
            int count;
            if ("table".equals(kind)) {
                count=Part2TableViews.replace(name,(String)definition.get("query"));
            } else if ("weighted".equals(kind)) {
                count=Part2WeightedViews.replace(name,(String)definition.get("query"));
            } else if ("record".equals(kind)) {
                String create=(String)definition.get("create");
                Map<String,Object> spec=(Map<String,Object>)definition.get("spec");
                Path prior=ParallelRecords.output;
                Path directory=Path.of((String)definition.get("output"));
                Files.createDirectories(directory);
                try {
                    ParallelRecords.output=directory;
                    ParallelRecords.specs.put(name,spec);
                    Main.recordTable.remove(name);
                    SnbNativeRecords.CACHE.remove(name);
                    GViewBoltBridge.command(create);
                    var records=Main.recordTable.get(name);
                    if (!(records instanceof FrozenIntegerRecords.Snapshot))
                        throw new IllegalStateException("View was not published: "+name);
                    if (!sourceAuditDeferred) {
                        Set<List<Integer>> remaining=new HashSet<>(records);
                        if (remaining.size()!=records.size())
                            throw new IllegalStateException("Duplicate view records: "+name);
                        String audit=(String)spec.get("audit_query");
                        try(var tx=Neo4jGraphConnector.db.beginTx();
                            var result=tx.execute("CYPHER runtime=slotted "+audit)) {
                            while(result.hasNext()) {
                                var row=result.next();
                                List<Integer> values=new ArrayList<>();
                                for(String column:result.columns())
                                    values.add(Math.toIntExact(((Number)row.get(column)).longValue()));
                                if(!remaining.remove(values))
                                    throw new IllegalStateException("View audit mismatch: "+name);
                            }
                        }
                        if(!remaining.isEmpty())
                            throw new IllegalStateException("Extra view records: "+name);
                    }
                    count=records.size();
                    Part2ViewAccess.replace(name,((Number)definition.get("key_column")).intValue(),records);
                } finally {
                    ParallelRecords.output=prior;
                }
            } else throw new IllegalArgumentException("Unknown view kind: "+kind);
            GViewBoltBridge.prepareStart=System.nanoTime();
            GViewBoltBridge.conversionEnd=GViewBoltBridge.prepareStart;
            GViewBoltBridge.ready=System.nanoTime();
            return Stream.of(new GViewBoltBridge.Row(Map.of("status",sourceAuditDeferred?"BUILT_AUDIT_DEFERRED":"PASS",
                    "source_audit_deferred",sourceAuditDeferred,"view",name,
                    "rows",count,"seconds",(System.nanoTime()-started)/1e9)));
        }
    }
}
