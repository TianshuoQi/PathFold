package main;

import java.util.*;
import java.util.stream.Stream;
import org.neo4j.procedure.*;

/** Export complete materialized table views to the Bolt client before query timing. */
public final class Part2RecordQuery {
    public static final class Row {
        public List<Object> values;
        Row(List<Object> values) { this.values = values; }
    }

    @Procedure(name="gview.exportRecords", mode=Mode.READ)
    public Stream<Row> export(@Name("view") String view) {
        if (view == null || !view.matches("V[A-Z0-9_]+"))
            throw new IllegalArgumentException("Invalid export view: " + view);
        Object rows = Main.recordTable.get(view);
        if (!(rows instanceof FrozenIntegerRecords.Snapshot))
            throw new IllegalStateException("View is not ready: " + view);
        return ((FrozenIntegerRecords.Snapshot)rows).stream()
                .map(record -> new Row(new ArrayList<Object>(record)));
    }

}
