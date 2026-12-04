from cot import container


def test_busy_ignores_keepers_and_endless_daemons():
    ps = """PID COMMAND
1 /sbin/docker-init -- sleep infinity
7 sleep infinity
9 adb -L tcp:5037 fork-server server --reply-fd 4
12 claude --output-format stream-json
13 /usr/lib/jvm/temurin-21-jdk-amd64/bin/java -Xmx2g org.gradle.launcher.daemon.bootstrap.GradleDaemon 9.8.1
14 /usr/bin/java -cp x org.jetbrains.kotlin.daemon.KotlinCompileDaemon
"""
    assert container.busy(ps) == []


def test_busy_reports_real_work():
    ps = """PID COMMAND
1 /sbin/docker-init -- sleep infinity
20 /usr/bin/node /work/node_modules/.bin/vite --port 5173
21 /usr/lib/jvm/temurin-21-jdk-amd64/bin/java -jar server.jar
"""
    assert container.busy(ps) == ["node", "java"]
