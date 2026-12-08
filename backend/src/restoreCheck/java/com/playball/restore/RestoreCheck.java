package com.playball.restore;

import com.playball.kbopredictor.prediction.service.OddsCalculator;
import com.playball.kbopredictor.reconciliation.FinancialReconciliationService;
import com.playball.kbopredictor.reconciliation.ReconciliationResult;
import org.springframework.context.annotation.AnnotationConfigApplicationContext;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.jdbc.datasource.DataSourceTransactionManager;
import org.springframework.jdbc.datasource.SingleConnectionDataSource;
import org.springframework.transaction.annotation.EnableTransactionManagement;
import org.springframework.transaction.support.TransactionTemplate;

import java.io.OutputStream;
import java.io.PrintStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.sql.DriverManager;
import java.util.EnumMap;
import java.util.List;
import java.util.Properties;
import java.util.function.LongFunction;

public final class RestoreCheck {
    @EnableTransactionManagement
    static class Transactions {}

    static final class Counts {
        long targets;
        long checked;
        final EnumMap<ReconciliationResult.Status, Long> states =
                new EnumMap<>(ReconciliationResult.Status.class);

        boolean complete() {
            return targets > 0 && checked == targets;
        }

        void print(PrintStream out, String scope) {
            out.printf("%s targets=%d checked=%d", scope, targets, checked);
            for (var status : ReconciliationResult.Status.values()) {
                out.printf(" %s=%d", status, states.getOrDefault(status, 0L));
            }
            out.println();
        }
    }

    public static void main(String[] args) {
        long start = System.nanoTime();
        PrintStream report = System.out;
        // Only this dedicated process owns these streams. Libraries and driver errors
        // must never emit connection details, bind values or exception messages.
        var silent = new PrintStream(OutputStream.nullOutputStream());
        System.setOut(silent);
        System.setErr(silent);
        var users = new Counts();
        var games = new Counts();
        int errors = 0;
        try {
            if (args.length != 1) throw new IllegalArgumentException();
            run(Path.of(args[0]), users, games);
        } catch (Exception | LinkageError failure) {
            errors++;
        }
        users.print(report, "users");
        games.print(report, "games");
        report.printf("execution_errors=%d elapsed_ms=%d%n", errors, (System.nanoTime() - start) / 1_000_000);
        boolean normal = users.complete() && games.complete()
                && users.states.getOrDefault(ReconciliationResult.Status.NORMAL, 0L) == users.targets
                && games.states.getOrDefault(ReconciliationResult.Status.NORMAL, 0L) == games.targets;
        System.exit(errors > 0 ? 2 : normal ? 0 : 1);
    }

    private static void run(Path directory, Counts users, Counts games) throws Exception {
        Path root = directory.toRealPath();
        if (!root.getFileName().toString().startsWith("kbo-mysql-isolated-")) throw new IllegalArgumentException();
        Path data = root.resolve("data").toRealPath();
        if (!data.getParent().equals(root)) throw new IllegalArgumentException();
        int port = Integer.parseInt(Files.readString(root.resolve("audit-port")).trim());
        if (port < 1024 || port > 65535 || port == 3306 || port == 3307) throw new IllegalArgumentException();
        String password = Files.readString(root.resolve("audit-password"));
        if (!password.matches("[a-f0-9]{48}")) throw new IllegalArgumentException();
        var config = new Properties();
        try (var reader = Files.newBufferedReader(data.resolve("auto.cnf"))) {
            config.load(reader);
        }
        String uuid = config.getProperty("server-uuid");
        if (uuid == null || !uuid.matches("[0-9a-fA-F-]{36}")) throw new IllegalArgumentException();

        String url = "jdbc:mysql://127.0.0.1:" + port + "/kbo_restore?connectTimeout=3000&socketTimeout=15000";
        try (var connection = DriverManager.getConnection(url, "kbo_audit", password);
             var context = new AnnotationConfigApplicationContext()) {
            var source = new SingleConnectionDataSource(connection, true);
            var jdbc = new JdbcTemplate(source);
            jdbc.setQueryTimeout(10);
            boolean verified = Boolean.TRUE.equals(jdbc.queryForObject("""
                    SELECT VERSION(), @@port, @@datadir, DATABASE(), CURRENT_USER(), @@server_uuid,
                           CURRENT_ROLE(), @@partial_revokes
                    """, (rs, i) -> rs.getString(1).startsWith("8.4.") && rs.getInt(2) == port
                    && Path.of(rs.getString(3)).normalize().equals(data)
                    && "kbo_restore".equals(rs.getString(4)) && "kbo_audit@localhost".equals(rs.getString(5))
                    && uuid.equalsIgnoreCase(rs.getString(6)) && "NONE".equals(rs.getString(7))
                    && !rs.getBoolean(8)));
            List<String> grants = jdbc.queryForList("SHOW GRANTS", String.class);
            if (!verified || grants.size() != 2 || !grants.contains("GRANT USAGE ON *.* TO `kbo_audit`@`localhost`")
                    || !grants.contains("GRANT SELECT ON `kbo\\_restore`.* TO `kbo_audit`@`localhost`")) {
                throw new IllegalStateException();
            }

            var manager = new DataSourceTransactionManager(source);
            context.register(Transactions.class, FinancialReconciliationService.class, OddsCalculator.class);
            context.registerBean(JdbcTemplate.class, () -> jdbc);
            context.registerBean(DataSourceTransactionManager.class, () -> manager);
            // Use the same defaults as the a1193a6 recovery baseline, irrespective of host settings.
            context.getEnvironment().getPropertySources().addFirst(new org.springframework.core.env.MapPropertySource(
                    "restore", java.util.Map.of("app.reconciliation.max-rows", 1000, "app.odds.max", "10.00")));
            context.refresh();
            var service = context.getBean(FinancialReconciliationService.class);
            var snapshot = new TransactionTemplate(manager);
            snapshot.setReadOnly(true);
            snapshot.setIsolationLevel(TransactionTemplate.ISOLATION_REPEATABLE_READ);
            snapshot.executeWithoutResult(tx -> {
                // This version was reviewed against the a1193a6 Flyway V27 schema.
                // The separate Flyway validate step also verifies migration checksums.
                var versions = jdbc.queryForList(
                        "SELECT version FROM flyway_schema_history WHERE version IS NOT NULL ORDER BY installed_rank",
                        String.class);
                var expected = java.util.stream.IntStream.rangeClosed(1, 27).mapToObj(Integer::toString).toList();
                if (!versions.equals(expected) || jdbc.queryForObject(
                        "SELECT COUNT(*) FROM flyway_schema_history WHERE success = 0", Long.class) != 0L) {
                    throw new IllegalStateException();
                }
                scan(jdbc, "users", users, service::checkUser);
                scan(jdbc, "games", games, service::checkGame);
            });
        }
    }

    private static void scan(JdbcTemplate jdbc, String table, Counts counts,
                             LongFunction<ReconciliationResult> check) {
        counts.targets = jdbc.queryForObject("SELECT COUNT(*) FROM " + table, Long.class);
        Long last = null;
        while (true) {
            String sql = "SELECT id FROM " + table;
            List<Long> ids = last == null
                    ? jdbc.queryForList(sql + " ORDER BY id LIMIT 100", Long.class)
                    : jdbc.queryForList(sql + " WHERE id > ? ORDER BY id LIMIT 100", Long.class, last);
            if (ids.isEmpty()) return;
            for (long id : ids) {
                counts.states.merge(check.apply(id).status(), 1L, Long::sum);
                counts.checked++;
                last = id;
            }
        }
    }
}
