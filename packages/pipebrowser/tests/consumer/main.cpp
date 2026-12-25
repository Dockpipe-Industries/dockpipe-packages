#include <SpatialWeb/Browser/BrowserHostServices.h>
#include <SpatialWeb/Browser/BrowserExtensionStore.h>
#include <SpatialWeb/Browser/BrowserRuntime.h>
#include <SpatialWeb/Browser/BrowserWidget.h>



#include <QApplication>
#include <QPointer>
#include <QProcess>
#include <QTemporaryDir>
#include <QWebEngineProfile>
#include <QWebEngineView>
#include <memory>

int main(int argc, char **argv)
{
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QTemporaryDir storage;
    if (!storage.isValid())
        return 1;
    qputenv("XDG_DATA_HOME", storage.path().toUtf8());
    qputenv("XDG_CONFIG_HOME", storage.path().toUtf8());
    qputenv("XDG_CACHE_HOME", storage.path().toUtf8());
    QApplication application(argc, argv);
    QJsonObject preferences;
    BrowserHostServices::Adapter host;
    host.loadPreferences = [&preferences](QJsonObject &value) { value = preferences; return true; };
    host.savePreferences = [&preferences](const QJsonObject &value) { preferences = value; return true; };
    if (!BrowserHostServices::configure(std::move(host)))
        return 2;
    if (!BrowserRuntime::allowsUrl(QUrl("https://example.invalid"))
        || BrowserRuntime::allowsUrl(QUrl("file:///private")))
        return 3;

    const auto arguments = application.arguments();
    if (arguments.size() == 3 && arguments.at(1) == QStringLiteral("--isolated-profile")) {
        BrowserSessionOptions isolatedOptions;
        isolatedOptions.contextId = QStringLiteral("installed-consumer");
        isolatedOptions.persistentStoragePath = arguments.at(2);
        isolatedOptions.allowExtensionInstallation = false;
        BrowserWidget isolated(isolatedOptions);
        if (!isolated.activeView() || BrowserExtensionStore::forProfile(isolated.activeView()->page()->profile()))
            return 12;

        return isolated.sessionError().isEmpty() && isolated.saveSession() ? 0 : 11;
    }
    auto first = std::make_unique<BrowserWidget>();
    auto second = std::make_unique<BrowserWidget>();
    first->setCanvasPresentationEnabled(true);
    second->setCanvasPresentationEnabled(true);
    auto *view = first->activeView();
    if (!view || view->page()->profile()->persistentCookiesPolicy() != QWebEngineProfile::NoPersistentCookies)
        return 4;
    QPointer<QWebEngineProfile> profile(view->page()->profile());
    if (!first->moveTabTo(view, second.get()))
        return 5;
    first.reset();
    if (!profile || view->page()->profile() != profile)
        return 6;
    second.reset();
    if (!profile.isNull())
        return 7;

    QProcess isolated;
    isolated.setProcessChannelMode(QProcess::ForwardedChannels);
    isolated.start(application.applicationFilePath(),
        {QStringLiteral("--isolated-profile"), storage.filePath(QStringLiteral("isolated"))});
    if (!isolated.waitForStarted(5000) || !isolated.waitForFinished(20000)
        || isolated.exitStatus() != QProcess::NormalExit || isolated.exitCode() != 0)
        return 11;

    return 0;
}
