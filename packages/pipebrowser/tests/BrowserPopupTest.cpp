#include "BrowserWidget.h"

#include <QApplication>
#include <QElapsedTimer>
#include <QLabel>
#include <QPointer>
#include <QTabBar>
#include <QTcpServer>
#include <QTcpSocket>
#include <QTest>
#include <QWebEnginePage>
#include <QWebEngineProfile>
#include <QWebEngineView>
#include <cstdio>
#include <functional>
#include <memory>
#include <optional>

namespace {
bool waitUntil(const std::function<bool()> &predicate)
{
    QElapsedTimer timer;
    timer.start();
    while (timer.elapsed() < 15000) {
        QApplication::processEvents();
        if (predicate())
            return true;

        QTest::qWait(10);
    }
    return false;
}

QVariant evaluate(QWebEnginePage *page, const QString &script)
{
    auto result = std::make_shared<std::optional<QVariant>>();
    page->runJavaScript(script, [result](const QVariant &value) {
        *result = value;
    });
    waitUntil([&] { return result->has_value(); });
    return result->value_or(QVariant());
}

void serve(QTcpSocket *socket)
{
    QObject::connect(socket, &QTcpSocket::disconnected, socket, &QObject::deleteLater);
    QObject::connect(socket, &QTcpSocket::readyRead, socket, [socket] {
        QByteArray request = socket->property("request").toByteArray();
        request.append(socket->read(8192 - request.size()));
        socket->setProperty("request", request);
        if (!request.contains("\r\n\r\n")) {
            if (request.size() >= 8192)
                socket->abort();
            return;
        }

        if (request.startsWith("GET /authorize ")) {
            socket->write("HTTP/1.1 302 Found\r\nLocation: /callback\r\nContent-Length: 0\r\nConnection: close\r\n\r\n");
            socket->disconnectFromHost();
            return;
        }

        const QByteArray body = request.startsWith("GET /callback ")
            ? QByteArray(R"HTML(<!doctype html><script>
                opener.postMessage(document.cookie, location.origin);
                setTimeout(() => window.close(), 300);
                </script>)HTML")
            : QByteArray(R"HTML(<!doctype html><style>body{margin:0}button{width:200px;height:80px}</style>
                <button onclick="child = window.open('', '_blank');
                    setTimeout(() => child.location = '/authorize', 700)">Sign in</button>
                <script>
                document.cookie = 'popup_session=present; SameSite=Lax; path=/';
                let child;
                window.authResult = '';
                addEventListener('message', event => {
                    if (event.origin === location.origin) window.authResult = event.data;
                });
                </script>)HTML");
        socket->write("HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: "
            + QByteArray::number(body.size()) + "\r\nConnection: close\r\n\r\n" + body);
        socket->disconnectFromHost();
    });
}
}

#define CHECK_POPUP(expression) \
    do { \
        if (!(expression)) { \
            std::fprintf(stderr, "Popup check failed at line %d: %s\n", __LINE__, #expression); \
            return 1; \
        } \
    } while (false)

int main(int argc, char **argv)
{
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QApplication application(argc, argv);
    QTcpServer server;
    CHECK_POPUP(server.listen(QHostAddress::LocalHost));
    QObject::connect(&server, &QTcpServer::newConnection, &server, [&] {
        while (auto *socket = server.nextPendingConnection())
            serve(socket);
    });

    BrowserWidget browser;
    browser.resize(900, 700);
    browser.show();
    auto *opener = browser.activeView();
    CHECK_POPUP(opener);
    bool loaded = false;
    QObject::connect(opener, &QWebEngineView::loadFinished, &browser, [&](bool success) { loaded = success; });
    opener->load(QUrl(QStringLiteral("http://127.0.0.1:%1/").arg(server.serverPort())));
    CHECK_POPUP(waitUntil([&] { return loaded; }));
    auto *tabs = browser.findChild<QTabBar *>();
    CHECK_POPUP(tabs && tabs->count() == 1);

    // Evaluation supplies no native input gesture, so this must remain blocked.
    evaluate(opener->page(), QStringLiteral("window.open('/unsolicited', '_blank'); true"));
    QTest::qWait(300);
    CHECK_POPUP(tabs->count() == 1);
    auto *status = browser.findChild<QLabel *>("browserStatus");
    CHECK_POPUP(status && status->text().contains("blocked"));

    // Hit Chromium's input surface: runJavaScript(click()) cannot prove a user gesture.
    CHECK_POPUP(waitUntil([&] { return opener->focusProxy() != nullptr; }));
    QTest::mouseClick(opener->focusProxy(), Qt::LeftButton, Qt::NoModifier, QPoint(70, 35));
    CHECK_POPUP(waitUntil([&] { return tabs->count() == 2; }));
    QPointer<QWebEngineView> child = browser.activeView();
    CHECK_POPUP(child && child != opener);
    CHECK_POPUP(child->page()->profile() == opener->page()->profile());
    CHECK_POPUP(waitUntil([&] { return tabs->count() == 1; }));
    CHECK_POPUP(!child && browser.activeView() == opener);
    CHECK_POPUP(evaluate(opener->page(), QStringLiteral("window.authResult")).toString().contains("popup_session=present"));

    // An ordinary tab cannot be closed through this popup-only lifecycle handler.
    evaluate(opener->page(), QStringLiteral("window.close(); true"));
    QTest::qWait(100);
    CHECK_POPUP(tabs->count() == 1);
    return 0;
}
