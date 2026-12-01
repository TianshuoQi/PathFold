package main;

import java.util.*;
import org.neo4j.procedure.*;

/** Indexed, read-only access to already materialized G-View record views. */
public final class Part2ViewAccess {
    static final Map<String,Index> indexes = new HashMap<>();
    static final class Index {
        final int keyColumn, width;
        final int[] offsets, values;
        Index(List<List<Integer>> rows, int keyColumn) {
            if (!(rows instanceof FrozenIntegerRecords.Snapshot))
                throw new IllegalStateException("View is not published");
            this.keyColumn=keyColumn; width=rows.isEmpty() ? keyColumn+1 : rows.get(0).size();
            if (keyColumn<0 || keyColumn>=width) throw new IllegalArgumentException("Invalid key column");
            int max=-1;
            for (var row:rows) {
                if (row.size()!=width || row.get(keyColumn)<0) throw new IllegalArgumentException("Invalid record");
                max=Math.max(max,row.get(keyColumn));
            }
            offsets=new int[Math.addExact(max,2)];
            for (var row:rows) offsets[row.get(keyColumn)+1]++;
            for (int i=1;i<offsets.length;i++) offsets[i]=Math.addExact(offsets[i],offsets[i-1]);
            values=new int[Math.multiplyExact(rows.size(),width)];
            int[] next=offsets.clone();
            for (var row:rows) {
                int at=next[row.get(keyColumn)]++*width;
                for (int col=0;col<width;col++) values[at+col]=row.get(col);
            }
        }
        List<List<Long>> get(long key) {
            if (key<0 || key+1>=offsets.length) return List.of();
            int first=offsets[(int)key],end=offsets[(int)key+1];
            List<List<Long>> result=new ArrayList<>(end-first);
            for (int row=first;row<end;row++) {
                List<Long> fields=new ArrayList<>(width);
                for (int col=0;col<width;col++) fields.add((long)values[row*width+col]);
                result.add(fields);
            }
            return result;
        }
    }
    static void prepare(Map<String,Integer> viewKeys) {
        if (!indexes.isEmpty()) throw new IllegalStateException("Indexes already prepared");
        for (var pair:viewKeys.entrySet()) {
            var rows=Main.recordTable.get(pair.getKey().split("@",2)[0]);
            if (rows==null) throw new IllegalStateException("Missing materialized view "+pair.getKey());
            indexes.put(pair.getKey(),new Index(rows,pair.getValue()));
        }
    }
    static void replace(String name,int keyColumn,List<List<Integer>> rows) {
        indexes.put(name,new Index(rows,keyColumn));
    }
    @UserFunction(name="gview.records")
    @Description("Read rows from a prepared G-View table view by its indexed entity id")
    public List<List<Long>> records(@Name("view") String view,@Name("key") Long key) {
        var index=indexes.get(view);
        if (index==null) throw new IllegalArgumentException("Unprepared G-View lookup: "+view);
        if (key==null) return List.of();
        return index.get(key);
    }
}
