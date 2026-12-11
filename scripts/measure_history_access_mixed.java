import java.io.PrintWriter;
import java.net.URI;
import java.nio.file.*;
import java.util.*;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.node.ObjectNode;

class HistoryMixBenchmark {
    // A scheduled read follows a write and may select any record already in this batch.
    static List<Integer> readPlan(int reads, Random random) {
        List<Integer> plan = new ArrayList<>();
        for (int i = 0; i < 100; i++) {
            plan.add((i + 1) % (100 / reads) == 0 ? random.nextInt(i + 1) : -1);
        }
        return plan;
    }

    static long timedBatch(HistoryAccessBenchmark.Store store,
                           List<HistoryAccessBenchmark.Item> items, List<Integer> reads, URI endpoint)
            throws Exception {
        byte[][] answers = new byte[100][];
        long start = System.nanoTime();
        for (int i = 0; i < 100; i++) {
            store.write(items.get(i));
            int sourceIndex = reads.get(i);
            if (sourceIndex >= 0) answers[i] = store.read(items.get(sourceIndex).id(), endpoint);
        }
        long elapsed = System.nanoTime() - start;
        for (int i = 0; i < 100; i++) {
            if (answers[i] == null) continue;
            var item = items.get(reads.get(i));
            ObjectNode expected = ((ObjectNode) item.sample()).deepCopy();
            expected.put("request_id", item.id());
            JsonNode received = HistoryAccessBenchmark.JSON.readTree(answers[i]);
            if (received.get("features").size() != 17 || !expected.equals(received)) {
                throw new IllegalStateException("Mixed workload response mismatch " + item.id());
            }
        }
        return elapsed;
    }

    static void stage(HistoryAccessBenchmark.Store[] stores, List<JsonNode> samples, Random random, URI endpoint,
                      int rounds, PrintWriter out, boolean measure) throws Exception {
        for (int round = 0; round < rounds; round++) {
            var rates = new ArrayList<>(List.of(1, 10, 100));
            Collections.shuffle(rates,random);
            for (int reads : rates) {
                var items = HistoryAccessBenchmark.items(samples,100,random);
                var plan = readPlan(reads,random);
                int first = (round + reads % 3) % 2;
                for (int order = 0; order < 2; order++) {
                    int index = (first + order) % 2;
                    long nanos = timedBatch(stores[index],items,plan,endpoint);
                    if (measure) out.println(round + "," + reads + "," + (order+1) + ","
                            + (index == 0 ? "B" : "C") + "," + nanos);
                }
            }
        }
    }

    public static void main(String[] args) throws Exception {
        Path directory = Path.of(args[0]);
        List<JsonNode> fixtures = Files.readAllLines(Path.of(args[1])).stream()
                .map(HistoryAccessBenchmark.JSON::readTree).toList();
        URI endpoint = URI.create(args[2]+"/internal/prepare");
        Random random = new Random(Long.parseLong(args[3]));
        try (var b = new HistoryAccessBenchmark.Store(directory.resolve("B"),false);
             var c = new HistoryAccessBenchmark.Store(directory.resolve("C"),true);
             var out = new PrintWriter(args[4],java.nio.charset.StandardCharsets.UTF_8)) {
            out.println("round,reads_per_100_writes,within_pair_order,scheme,elapsed_ns");
            var stores = new HistoryAccessBenchmark.Store[]{b,c};
            stage(stores,fixtures,random,endpoint,Integer.parseInt(args[5]),out,false);
            stage(stores,fixtures,random,endpoint,Integer.parseInt(args[6]),out,true);
            if (out.checkError()) throw new java.io.IOException("Unable to save batch timings");
        }
    }
}
