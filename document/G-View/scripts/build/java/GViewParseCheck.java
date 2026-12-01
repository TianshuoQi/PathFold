package main;
import java.nio.file.*;
import java.util.*;
import org.antlr.v4.runtime.*;
import gen.*;

/** Parse every CREATE VIEW text (one per line of the input file) with G-View's own grammar. */
public final class GViewParseCheck {
    public static void main(String[] args) throws Exception {
        int bad = 0;
        for (String line : Files.readAllLines(Path.of(args[0]))) {
            if (line.isBlank()) continue;
            List<String> errors = new ArrayList<>();
            var lexer = new ViewLexer(CharStreams.fromString(line));
            var parser = new ViewParser(new CommonTokenStream(lexer));
            BaseErrorListener listener = new BaseErrorListener() {
                @Override public void syntaxError(Recognizer<?, ?> r, Object o, int l, int c, String msg, RecognitionException e) {
                    errors.add(c + ": " + msg);
                }
            };
            lexer.removeErrorListeners(); parser.removeErrorListeners();
            lexer.addErrorListener(listener); parser.addErrorListener(listener);
            parser.root();
            String name = line.split(" ")[3];
            if (errors.isEmpty()) System.out.println("OK   " + name);
            else { bad++; System.out.println("FAIL " + name + " " + errors); }
        }
        System.exit(bad == 0 ? 0 : 1);
    }
}
