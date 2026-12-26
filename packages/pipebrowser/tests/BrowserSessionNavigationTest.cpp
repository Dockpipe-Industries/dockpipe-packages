#include "BrowserWidget.h"

#include <QApplication>
#include <QFile>
#include <QJsonArray>
#include <QJsonDocument>
#include <QJsonObject>
#include <QProcess>
#include <QSignalSpy>
#include <QTcpServer>
#include <QTcpSocket>
#include <QTemporaryDir>
#include <QWebEngineView>
#include <cstdio>
#include <memory>

#define CHECK_NAVIGATION(expression) \
    do { \
        if (!(expression)) { \
            std::fprintf(stderr, "Session navigation check failed at line %d: %s\n", __LINE__, #expression); \
            return 1; \
        } \
    } while (false)

namespace {
void serveRedirect(QTcpSocket *socket)
{
    auto input = std::make_shared<QByteArray>();
    QObject::connect(socket, &QTcpSocket::disconnected, socket, &QObject::deleteLater);
    QObject::connect(socket, &QTcpSocket::readyRead, socket, [socket, input] {
        input->append(socket->read(8192 - input->size()));
        if (!input->contains("\r\n\r\n")) {
            if (input->size() == 8192)
                socket->abort();
            return;
        }

        if (input->startsWith("GET /redirect ")) {
            socket->write("HTTP/1.1 302 Found\r\nLocation: /landing\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
        } else {
            socket->write("HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 7\r\nConnection: close\r\n\r\nLanding");
        }
        socket->disconnectFromHost();
    });
}

QJsonArray savedTabs(const QString &fileName)
{
    QFile file(fileName);
    if (!file.open(QIODevice::ReadOnly))
        return {};
    return QJsonDocument::fromJson(file.readAll()).object().value("tabs").toArray();
}
}

int main(int argc, char **argv)
{
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QApplication application(argc, argv);

    const auto arguments = application.arguments();
    if (arguments.size() == 1) {
        QTemporaryDir storage;
        CHECK_NAVIGATION(storage.isValid());
        QProcess child;
        child.setProcessChannelMode(QProcess::ForwardedChannels);
        child.start(application.applicationFilePath(), {QStringLiteral("--fixture"), storage.path()});
        CHECK_NAVIGATION(child.waitForStarted(5000));
        CHECK_NAVIGATION(child.waitForFinished(25000));
        CHECK_NAVIGATION(child.exitStatus() == QProcess::NormalExit && child.exitCode() == 0);
        return 0;
    }
    CHECK_NAVIGATION(arguments.size() == 3 && arguments.at(1) == QStringLiteral("--fixture"));

    QTcpServer server;
    CHECK_NAVIGATION(server.listen(QHostAddress::LocalHost));
    QObject::connect(&server, &QTcpServer::newConnection, &server, [&server] {
        while (auto *socket = server.nextPendingConnection())
            serveRedirect(socket);
    });

    const QString origin = QStringLiteral("http://127.0.0.1:%1").arg(server.serverPort());
    const QString requested = origin + QStringLiteral("/redirect");
    const QString landed = origin + QStringLiteral("/landing");

    BrowserSessionOptions options;
    options.contextId = QStringLiteral("restore-navigation");
    options.persistentStoragePath = arguments.at(2);
    const QString statePath = options.persistentStoragePath + QStringLiteral("/session.json");
    {
        QFile state(statePath);
        CHECK_NAVIGATION(state.open(QIODevice::WriteOnly));
        const QJsonArray urls{requested, QStringLiteral("chrome-extension://aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/popup.html")};
        const auto json = QJsonDocument(QJsonObject{{"version", 1}, {"context", options.contextId},
            {"tabs", urls}, {"active", 0}, {"history", QJsonArray()}}).toJson();
        CHECK_NAVIGATION(state.write(json) == json.size());
    }

    BrowserWidget browser(options);
    CHECK_NAVIGATION(browser.activeView());
    CHECK_NAVIGATION(browser.sessionError().isEmpty());
    CHECK_NAVIGATION(browser.saveSession());
    const QJsonArray pending = savedTabs(statePath);
    CHECK_NAVIGATION(pending.size() == 2 && pending.at(0).toString() == requested && pending.at(1).toString().isEmpty());

    QSignalSpy loaded(browser.activeView(), &QWebEngineView::loadFinished);
    CHECK_NAVIGATION(loaded.wait(15000));
    CHECK_NAVIGATION(loaded.last().first().toBool());
    CHECK_NAVIGATION(browser.activeView()->url() == QUrl(landed));
    CHECK_NAVIGATION(browser.saveSession() && savedTabs(statePath).at(0).toString() == landed);

    return 0;
}
