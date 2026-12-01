package com.playball.kbopredictor.auth.service;

import com.playball.kbopredictor.auth.exception.AuthRateLimitException;
import org.junit.jupiter.api.Test;

import java.time.Duration;
import java.util.ArrayList;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatExceptionOfType;

class AuthRateLimiterTest {

    private final AtomicLong now = new AtomicLong();
    private final AuthRateLimiter limiter = new AuthRateLimiter(now::get, 128);

    @Test
    void sameAccountAtDifferentIpAndDifferentAccountAtSameIpRemainIndependent() {
        for (int i = 0; i < 10; i++) limiter.checkLogin("ip-1", "user@example.com");
        assertThatExceptionOfType(AuthRateLimitException.class)
                .isThrownBy(() -> limiter.checkLogin("ip-1", "user@example.com"))
                .satisfies(exception -> assertThat(exception.getRetryAfterSeconds()).isEqualTo(300));
        limiter.checkLogin("ip-2", "user@example.com");
        limiter.checkLogin("ip-1", "different@example.com");

        now.set(Duration.ofMinutes(5).toNanos() - 1);
        assertThatExceptionOfType(AuthRateLimitException.class)
                .isThrownBy(() -> limiter.checkLogin("ip-1", "user@example.com"))
                .satisfies(exception -> assertThat(exception.getRetryAfterSeconds()).isEqualTo(1));
        now.incrementAndGet();
        limiter.checkLogin("ip-1", "user@example.com");
    }

    @Test
    void ipBudgetStillAppliesWhenEmailsRotateAndIsSeparateFromSignup() {
        for (int i = 0; i < 60; i++) limiter.checkLogin("ip-1", "user" + i + "@example.com");
        assertThatExceptionOfType(AuthRateLimitException.class)
                .isThrownBy(() -> limiter.checkLogin("ip-1", "other@example.com"));
        limiter.checkLogin("ip-2", "other@example.com");
        limiter.checkSignup("ip-1");
    }

    @Test
    void signupIsIpScopedAndRecoversAfterItsOwnWindow() {
        for (int i = 0; i < 8; i++) limiter.checkSignup("ip-1");
        assertThatExceptionOfType(AuthRateLimitException.class)
                .isThrownBy(() -> limiter.checkSignup("ip-1"))
                .satisfies(exception -> assertThat(exception.getRetryAfterSeconds()).isEqualTo(900));
        limiter.checkSignup("ip-2");
        limiter.checkLogin("ip-1", "new@example.com");

        now.set(Duration.ofMinutes(15).toNanos());
        limiter.checkSignup("ip-1");
    }

    @Test
    void capacityRejectsNewKeysUntilExpiredBucketsCanBeRemoved() {
        var bounded = new AuthRateLimiter(now::get, 2);
        bounded.checkSignup("ip-1");
        now.set(Duration.ofSeconds(1).toNanos());
        bounded.checkSignup("ip-2");
        assertThatExceptionOfType(AuthRateLimitException.class)
                .isThrownBy(() -> bounded.checkSignup("ip-3"))
                .satisfies(exception -> assertThat(exception.getRetryAfterSeconds()).isEqualTo(899));
        bounded.checkSignup("ip-2");

        now.set(Duration.ofMinutes(15).toNanos());
        bounded.checkSignup("ip-3");
        assertThatExceptionOfType(AuthRateLimitException.class)
                .isThrownBy(() -> bounded.checkSignup("ip-4"))
                .satisfies(exception -> assertThat(exception.getRetryAfterSeconds()).isEqualTo(1));
    }

    @Test
    void simultaneousAttemptsCannotOvershootLoginOrSignupBudget() throws Exception {
        assertThat(concurrentAdmissions(() -> limiter.checkLogin("ip-1", "same@example.com"))).isEqualTo(10);
        assertThat(concurrentAdmissions(() -> limiter.checkSignup("ip-1"))).isEqualTo(8);
    }

    private long concurrentAdmissions(Runnable attempt) throws Exception {
        var start = new CountDownLatch(1);
        try (var executor = Executors.newVirtualThreadPerTaskExecutor()) {
            var results = new ArrayList<Future<Boolean>>();
            for (int i = 0; i < 24; i++) {
                results.add(executor.submit(() -> {
                    start.await();
                    try {
                        attempt.run();
                        return true;
                    } catch (AuthRateLimitException exception) {
                        return false;
                    }
                }));
            }
            start.countDown();
            long admitted = 0;
            for (var result : results) {
                if (result.get(5, TimeUnit.SECONDS)) admitted++;
            }
            return admitted;
        }
    }
}
