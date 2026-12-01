package com.playball.kbopredictor.auth.service;

import com.playball.kbopredictor.auth.exception.AuthRateLimitException;
import org.springframework.stereotype.Service;

import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.function.LongSupplier;

@Service
public class AuthRateLimiter {

    private static final int MAX_KEYS_PER_WINDOW = 16_384;
    private static final Duration LOGIN_WINDOW = Duration.ofMinutes(5);
    private static final Duration SIGNUP_WINDOW = Duration.ofMinutes(15);
    private static final String LOGIN_MESSAGE = "로그인 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.";
    private static final String SIGNUP_MESSAGE = "회원가입 요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.";

    private final LongSupplier nanoTime;
    private final Window<String> loginByIp;
    private final Window<LoginKey> loginByIpAndEmail;
    private final Window<String> signupByIp;

    public AuthRateLimiter() {
        this(System::nanoTime, MAX_KEYS_PER_WINDOW);
    }

    AuthRateLimiter(LongSupplier nanoTime, int maxKeys) {
        this.nanoTime = nanoTime;
        loginByIp = new Window<>(60, LOGIN_WINDOW, maxKeys, LOGIN_MESSAGE);
        loginByIpAndEmail = new Window<>(10, LOGIN_WINDOW, maxKeys, LOGIN_MESSAGE);
        signupByIp = new Window<>(8, SIGNUP_WINDOW, maxKeys, SIGNUP_MESSAGE);
    }

    public synchronized void checkLogin(String clientIp, String normalizedEmail) {
        long now = nanoTime.getAsLong();
        // Repeated requests to an already limited pair still count against the IP budget.
        loginByIp.consume(clientIp, now);
        loginByIpAndEmail.consume(new LoginKey(clientIp, normalizedEmail), now);
    }

    public synchronized void checkSignup(String clientIp) {
        signupByIp.consume(clientIp, nanoTime.getAsLong());
    }

    private record LoginKey(String clientIp, String normalizedEmail) {}

    private static final class Window<K> {
        private final LinkedHashMap<K, Bucket> buckets = new LinkedHashMap<>();
        private final int limit;
        private final long windowNanos;
        private final int maxKeys;
        private final String message;

        private Window(int limit, Duration duration, int maxKeys, String message) {
            this.limit = limit;
            windowNanos = duration.toNanos();
            this.maxKeys = maxKeys;
            this.message = message;
        }

        private void consume(K key, long now) {
            // Fixed windows are inserted in expiry order. Blocked requests never extend expiry.
            while (!buckets.isEmpty() && remaining(buckets.firstEntry().getValue(), now) <= 0) {
                buckets.pollFirstEntry();
            }
            Bucket bucket = buckets.get(key);
            if (bucket == null) {
                if (buckets.size() >= maxKeys) {
                    throw limited(buckets.firstEntry().getValue(), now);
                }
                buckets.put(key, new Bucket(now));
            } else {
                if (bucket.count >= limit) {
                    throw limited(bucket, now);
                }
                bucket.count++;
            }
        }

        private long remaining(Bucket bucket, long now) {
            return windowNanos - (now - bucket.startedAt);
        }

        private AuthRateLimitException limited(Bucket bucket, long now) {
            return new AuthRateLimitException(message,
                    Math.ceilDiv(remaining(bucket, now), 1_000_000_000L));
        }
    }

    private static final class Bucket {
        private final long startedAt;
        private int count = 1;

        private Bucket(long startedAt) {
            this.startedAt = startedAt;
        }
    }
}
