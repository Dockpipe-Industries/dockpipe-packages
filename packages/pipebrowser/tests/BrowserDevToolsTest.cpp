#include "BrowserWidget.h"

#include <QAction>
#include <QApplication>
#include <QDialog>
#include <QElapsedTimer>
#include <QPointer>
#include <QPushButton>
#include <QSplitter>
#include <QTabBar>
#include <QTest>
#include <QWebEnginePage>
#include <QWebEngineView>
#include <cstdio>
#include <functional>
#include <memory>

namespace {
bool waitUntil(const std::function<bool()> &predicate)
{
    QElapsedTimer deadline;
    deadline.start();
    while (deadline.elapsed() < 15000) {
        QApplication::processEvents();
        if (predicate())
            return true;
        QTest::qWait(20);
    }
    return false;
}
}

#define CHECK_TOOLS(expression) \
    do { \
        if (!(expression)) { \
            std::fprintf(stderr, "DevTools check failed at line %d: %s\n", __LINE__, #expression); \
            return 1; \
        } \
    } while (false)

int main(int argc, char **argv)
{
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QApplication application(argc, argv);
    BrowserWidget browser;
    browser.resize(1200, 900);
    browser.show();
    auto *inspected = browser.activeView();
    CHECK_TOOLS(inspected);
    inspected->setUrl(QUrl("about:blank"));
    CHECK_TOOLS(waitUntil([&] { return inspected->url() == QUrl("about:blank"); }));
    auto *action = browser.findChild<QAction *>("browserDevToolsAction");
    CHECK_TOOLS(action);
    action->trigger();

    QPointer<QDialog> panel = browser.findChild<QDialog *>("browserDevTools");
    CHECK_TOOLS(panel && !panel->isWindow());
    auto *tools = panel->findChild<QWebEngineView *>("browserDevToolsView");
    CHECK_TOOLS(tools && inspected->page()->devToolsPage() == tools->page());
    CHECK_TOOLS(tools->page()->profile() == inspected->page()->profile());
    // A URL or loadFinished alone does not prove the frontend rendered. Wait
    // for real UI text, then verify that the renderer painted varied pixels.
    auto frontendReady = std::make_shared<bool>(false);
    CHECK_TOOLS(waitUntil([&] {
        tools->page()->runJavaScript(QStringLiteral(R"JS(
            (() => {
                const labels = [];
                function inspect(root) {
                    for (const node of root.querySelectorAll('*')) {
                        if (node.shadowRoot)
                            inspect(node.shadowRoot);
                        if (node.getAttribute('role') === 'tab' && node.getBoundingClientRect().width)
                            labels.push(node.getAttribute('id') || node.innerText);
                    }
                }
                inspect(document);
                return labels.join(' ');
            })()
        )JS"), [frontendReady](const QVariant &value) {
            const QString labels = value.toString();
            *frontendReady = labels.contains("elements", Qt::CaseInsensitive)
                && labels.contains("console", Qt::CaseInsensitive);
        });
        return *frontendReady;
    }));
    CHECK_TOOLS(waitUntil([&] {
        const QImage image = tools->grab().toImage();
        if (image.isNull())
            return false;
        const QRgb first = image.pixel(0, 0);
        for (int y = 0; y < image.height(); y += 7) {
            for (int x = 0; x < image.width(); x += 7) {
                if (image.pixel(x, y) != first)
                    return true;
            }
        }
        return false;
    }));

    auto *splitter = qobject_cast<QSplitter *>(panel->parentWidget());
    CHECK_TOOLS(splitter && splitter->count() == 2);
    splitter->setSizes({300, 500});
    CHECK_TOOLS(panel->height() > 200);
    auto *dock = panel->findChild<QPushButton *>("browserDevToolsDock");
    CHECK_TOOLS(dock);
    dock->click();
    CHECK_TOOLS(panel->isWindow());
    dock->click();
    CHECK_TOOLS(!panel->isWindow() && panel->parentWidget() == splitter);
    browser.setBackgroundSuspended(true);
    browser.setBackgroundSuspended(false);
    CHECK_TOOLS(tools->page()->lifecycleState() == QWebEnginePage::LifecycleState::Active);

    auto *newTab = browser.findChild<QPushButton *>("browserNewTab");
    CHECK_TOOLS(newTab);
    newTab->click();
    auto *second = browser.activeView();
    CHECK_TOOLS(second && second != inspected);
    action->trigger();
    CHECK_TOOLS(second->page()->devToolsPage());
    CHECK_TOOLS(second->page()->devToolsPage() != inspected->page()->devToolsPage());
    browser.findChild<QTabBar *>("browserTabs")->setCurrentIndex(0);
    CHECK_TOOLS(browser.activeView() == inspected);
    panel->findChild<QPushButton *>("browserDevToolsClose")->click();
    CHECK_TOOLS(waitUntil([&] { return panel.isNull(); }));
    CHECK_TOOLS(!inspected->page()->devToolsPage());
    CHECK_TOOLS(second->page()->devToolsPage());
    action->trigger();
    CHECK_TOOLS(inspected->page()->devToolsPage());
    return 0;
}
