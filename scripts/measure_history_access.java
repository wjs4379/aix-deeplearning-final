import java.io.*;
import java.net.URI;
import java.net.http.*;
import java.nio.file.*;
import java.sql.*;
import java.time.Duration;
import java.util.*;
import tools.jackson.databind.JsonNode;
import tools.jackson.databind.json.JsonMapper;
import tools.jackson.databind.node.ObjectNode;

// Run via measure_history_access.py, which supplies the project's own H2 and Jackson.
class HistoryAccessBenchmark {
    static final JsonMapper JSON = JsonMapper.builder().build();
    static final HttpClient HTTP = HttpClient.newBuilder().version(HttpClient.Version.HTTP_1_1)
            .connectTimeout(Duration.ofSeconds(3)).build();
    record Item(String id, JsonNode sample) {}

    static class Store implements AutoCloseable {
        final boolean snapshot;
        final Connection db;
        final PreparedStatement save;
        final PreparedStatement load;

        Store(Path file, boolean snapshot) throws SQLException {
            this.snapshot = snapshot;
            db = DriverManager.getConnection("jdbc:h2:file:" + file + ";WRITE_DELAY=0", "sa", "");
            try (Statement stmt = db.createStatement()) {
                stmt.execute("CREATE TABLE history (id VARCHAR(36) PRIMARY KEY, request CLOB NOT NULL, "
                    + "prior BIGINT NOT NULL, version VARCHAR(128) NOT NULL, probability DOUBLE PRECISION NOT NULL"
                    + (snapshot ? ", features CLOB NOT NULL" : "") + ")");
            }
            save = db.prepareStatement("INSERT INTO history VALUES (" + (snapshot ? "?,?,?,?,?,?" : "?,?,?,?,?") + ")");
            load = db.prepareStatement("SELECT * FROM history WHERE id=?");
            db.setAutoCommit(false);
        }

        void write(Item item) throws SQLException {
            JsonNode s = item.sample();
            save.setString(1, item.id());
            save.setString(2, JSON.writeValueAsString(s.get("request")));
            save.setLong(3, s.get("repo_prior_prs").asLong());
            save.setString(4, s.get("model_version").asString());
            save.setDouble(5, s.get("merge_probability").asDouble());
            if (snapshot) save.setString(6, JSON.writeValueAsString(s.get("features")));
            if (save.executeUpdate() != 1) throw new IllegalStateException("Missing insert");
            db.commit();
        }

        byte[] read(String id, URI prepare) throws Exception {
            JsonNode request;
            long prior;
            String version;
            double probability;
            JsonNode features = null;
            load.setString(1, id);
            try (ResultSet r = load.executeQuery()) {
                if (!r.next()) throw new IllegalStateException("Missing record " + id);
                request = JSON.readTree(r.getString("request"));
                prior = r.getLong("prior");
                version = r.getString("version");
                probability = r.getDouble("probability");
                if (snapshot) features = JSON.readTree(r.getString("features"));
            }
            db.commit(); // Both reads release the local transaction before building the response.
            if (!snapshot) {
                ObjectNode effective = ((ObjectNode) request).deepCopy();
                effective.put("repo_prior_prs", prior);
                var req = HttpRequest.newBuilder(prepare).timeout(Duration.ofSeconds(5))
                    .header("Content-Type", "application/json")
                    .POST(HttpRequest.BodyPublishers.ofByteArray(JSON.writeValueAsBytes(effective))).build();
                var response = HTTP.send(req, HttpResponse.BodyHandlers.ofByteArray());
                if (response.statusCode() != 200) throw new IOException("prepare HTTP " + response.statusCode());
                JsonNode prepared = JSON.readTree(response.body());
                if (!version.equals(prepared.get("model_version").asString())) throw new IOException("Version mismatch");
                features = prepared.get("features");
            }
            ObjectNode result = JSON.createObjectNode();
            result.put("request_id", id);
            result.set("request", request);
            result.put("repo_prior_prs", prior);
            result.put("model_version", version);
            result.put("merge_probability", probability);
            result.set("features", features);
            return JSON.writeValueAsBytes(result);
        }

        @Override public void close() throws SQLException {
            try { save.close(); load.close(); } finally { db.close(); }
        }
    }

    static List<Item> items(List<JsonNode> fixtures, int count, Random random) {
        List<Item> batch = new ArrayList<>();
        for (int i = 0; i < count; i++) {
            String id = new UUID(random.nextLong(),random.nextLong()).toString();
            batch.add(new Item(id, fixtures.get(i % fixtures.size())));
        }
        Collections.shuffle(batch, random);
        return batch;
    }

    static void phase(Store[] stores, List<Item> batch, Random random, URI prepare,
                      PrintWriter output, boolean measure) throws Exception {
        for (String op : List.of("write", "read")) {
            if (op.equals("read")) Collections.shuffle(batch, random);
            // Each store goes first equally often, with independently shuffled blocks.
            int start = 0;
            for (int i = 0; i < batch.size(); i++) {
                if (i % 2 == 0) start = random.nextInt(2);
                int first = (start + i % 2) % 2;
                Item item = batch.get(i);
                for (int offset = 0; offset < 2; offset++) {
                    int index = (first + offset) % 2;
                    byte[] body = null;
                    long begin = System.nanoTime();
                    if (op.equals("write")) stores[index].write(item);
                    else body = stores[index].read(item.id(), prepare);
                    long nanos = System.nanoTime() - begin;
                    if (body != null) {
                        ObjectNode expected = ((ObjectNode) item.sample()).deepCopy();
                        expected.put("request_id",item.id());
                        if (expected.get("features").size() != 17 || !expected.equals(JSON.readTree(body))) {
                            throw new IllegalStateException("Response mismatch " + item.id());
                        }
                    }
                    if (measure) output.println(op + "," + i + "," + (offset+1) + ","
                        + (index == 0 ? "B" : "C") + "," + nanos);
                }
            }
        }
    }

    public static void main(String[] args) throws Exception {
        Path work = Path.of(args[0]);
        List<JsonNode> templates = Files.readAllLines(Path.of(args[1])).stream().map(JSON::readTree).toList();
        URI prepare = URI.create(args[2] + "/internal/prepare");
        Random random = new Random(Long.parseLong(args[3]));
        try (Store b = new Store(work.resolve("B"), false); Store c = new Store(work.resolve("C"), true);
             PrintWriter output = new PrintWriter(args[4], java.nio.charset.StandardCharsets.UTF_8)) {
            Store[] stores = {b,c};
            output.println("operation,pair,within_pair_order,scheme,elapsed_ns");
            phase(stores, items(templates, Integer.parseInt(args[5]), random), random, prepare, output, false);
            phase(stores, items(templates, Integer.parseInt(args[6]), random), random, prepare, output, true);
            if (output.checkError()) throw new IOException("Unable to save timings");
        }
    }
}
