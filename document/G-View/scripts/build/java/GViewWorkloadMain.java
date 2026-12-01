package main;
import java.util.*;
import java.nio.file.*;
import com.fasterxml.jackson.databind.ObjectMapper;
import org.neo4j.kernel.internal.GraphDatabaseAPI;
import org.neo4j.kernel.api.procedure.GlobalProcedures;

/**
 * Starts the embedded Neo4j store, checks its raw schema, builds the workload's
 * static G-View structures and serves native query and refresh procedures over Bolt.
 * Integer record views use CREATE VIEW. Table views retain numeric values, and
 * parameter-dependent views are refreshed for the selected query group.
 */
public final class GViewWorkloadMain {
    static final ObjectMapper JSON=new ObjectMapper();
    static void save(Path file,Object value)throws Exception {
        Path temp=file.resolveSibling(file.getFileName()+".tmp");JSON.writerWithDefaultPrettyPrinter().writeValue(temp.toFile(),value);Files.move(temp,file,StandardCopyOption.REPLACE_EXISTING);
    }
    @SuppressWarnings("unchecked")
    public static void main(String[] args)throws Exception {
        Map spec=JSON.readValue(Path.of(args[0]).toFile(),Map.class);Path output=Path.of((String)spec.get("output"));Files.createDirectories(output);
        ParallelRecords.output=output;ParallelRecords.workers=((Number)spec.get("workers")).intValue();
        ParallelRecords.specs=new HashMap<>((Map)spec.getOrDefault("views",Map.of()));
        Main.connector=new Neo4jGraphConnector("record");
        try {
            var db=(GraphDatabaseAPI)Neo4jGraphConnector.db;if(db==null)throw new IllegalStateException("Database failed to start");
            var procedures=db.getDependencyResolver().resolveDependency(GlobalProcedures.class);
            procedures.registerProcedure(GViewBoltBridge.class);
            procedures.registerProcedure(Part2Refresh.class);
            procedures.registerFunction(Part2ViewAccess.class);
            procedures.registerProcedure(Part2RecordQuery.class);
            procedures.registerProcedure(Part2WeightedViews.class);
            procedures.registerFunction(Part2WeightedViews.class);
            procedures.registerProcedure(Part2NativeQuery.class);
            for(Object query:(List)spec.getOrDefault("raw_checks",List.of()))
                try(var tx=db.beginTx();var r=tx.execute((String)query)){if(((Number)r.next().get("n")).longValue()!=0)throw new IllegalStateException("Database is not raw: "+query);}
            long start=System.nanoTime();Map<String,Object> inventory=new LinkedHashMap<>();
            for(Object command:(List)spec.getOrDefault("creates",List.of())) {
                String view=((String)command).split(" ")[3];
                save(output.resolve("build-state.json"),Map.of("status","CONSTRUCTING","view",view,"updated_at",System.currentTimeMillis()/1000.0));
                long viewStart=System.nanoTime();
                GViewBoltBridge.command((String)command);
                var records=Main.recordTable.get(view);if(!(records instanceof FrozenIntegerRecords.Snapshot))throw new IllegalStateException("View construction failed: "+view);
                inventory.put(view,Map.of("rows",records.size(),"status","BUILT","kind","record","seconds",(System.nanoTime()-viewStart)/1e9));
            }
            if(spec.containsKey("lookup_indexes"))
                Part2ViewAccess.prepare((Map<String,Integer>)spec.get("lookup_indexes"));
            if(spec.containsKey("table_views"))
                inventory.putAll(Part2TableViews.prepare((Map<String,String>)spec.get("table_views")));
            long built=System.nanoTime();GViewBoltBridge.prepareStart=built;
            GViewBoltBridge.conversionEnd=System.nanoTime();GViewBoltBridge.ready=System.nanoTime();
            save(output.resolve("preparation.json"),Map.of("status","READY","inventory",inventory,"view_construction_seconds",(built-start)/1e9,"workers",ParallelRecords.workers,"ready_ns",GViewBoltBridge.ready));
            save(output.resolve("build-state.json"),Map.of("status","ALL_VIEWS_READY","updated_at",System.currentTimeMillis()/1000.0));
            Files.writeString(output.resolve("READY"),"ready\n");while(!Files.exists(output.resolve("STOP")))Thread.sleep(1000);
        } catch(Throwable e) {
            save(output.resolve("build-failure.json"),Map.of("status","FAILED","error",e.toString(),"updated_at",System.currentTimeMillis()/1000.0));throw e;
        } finally {Main.connector.shutdown();}
    }
}
