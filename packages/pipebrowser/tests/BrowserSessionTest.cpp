#include "BrowserRuntime.h"
#include "BrowserExtensionStore.h"
#include "BrowserWidget.h"
#include "BrowserExtensionsDialog.h"

#include <QApplication>
#include <QAction>
#include <QDeadlineTimer>
#include <QDir>
#include <QLabel>
#include <QFile>
#include <QLockFile>
#include <QPointer>
#include <QProcess>
#include <QPushButton>
#include <QTemporaryDir>
#include <QWebEngineProfile>
#include <QWebEngineProfileBuilder>
#include <QWebEngineView>
#include <cstdio>

#define CHECK_SESSION(expression) \
    do { \
        if (!(expression)) { \
            std::fprintf(stderr, "Session check failed at line %d: %s\n", __LINE__, #expression); \
            return 1; \
        } \
    } while (false)

static int holdSession(BrowserSessionOptions options)
{
    int configuredPages = 0;
    options.configurePage = [&configuredPages](QWebEnginePage *page) {
        ++configuredPages;
        page->setProperty("trustedConfigured", true);
    };
    QPointer<QWebEngineProfile> releasedProfile;
    {
        BrowserWidget browser(options);
        CHECK_SESSION(browser.sessionError().isEmpty());
        CHECK_SESSION(browser.activeView());
        CHECK_SESSION(browser.activeView()->page()->property("trustedConfigured").toBool());
        releasedProfile = browser.activeView()->page()->profile();
        CHECK_SESSION(releasedProfile->persistentCookiesPolicy() == QWebEngineProfile::ForcePersistentCookies);
        browser.navigate(QUrl("about:blank"));
        browser.findChild<QPushButton *>("browserNewTab")->click();
        CHECK_SESSION(configuredPages == 2);
        CHECK_SESSION(browser.saveSession());
        BrowserWidget duplicate(options);
        CHECK_SESSION(!duplicate.activeView());
        CHECK_SESSION(!duplicate.sessionError().isEmpty());
        BrowserSessionOptions other = options;
        other.contextId = "private-context-b";
        other.persistentStoragePath += "-isolated";
        BrowserWidget isolated(other);
        CHECK_SESSION(isolated.activeView());
        CHECK_SESSION(isolated.activeView()->page()->profile() != releasedProfile);
        browser.setCanvasPresentationEnabled(true);
        isolated.setCanvasPresentationEnabled(true);
        CHECK_SESSION(!browser.moveTabTo(browser.activeView(), &isolated));
    }
    CHECK_SESSION(releasedProfile.isNull());
    BrowserWidget duplicate(options);
    CHECK_SESSION(!duplicate.activeView());
    CHECK_SESSION(!duplicate.sessionError().isEmpty());

    std::puts("profile-closed");
    std::fflush(stdout);
    CHECK_SESSION(std::getchar() == EOF);
    return 0;
}

static bool waitForChild(QProcess &child)
{
    if (child.waitForFinished(15000)
        && child.exitStatus() == QProcess::NormalExit && child.exitCode() == 0)
        return true;

    std::fprintf(stderr, "Browser child failed: %s\n", child.readAllStandardError().constData());
    return false;
}

static int upgradePreview(const BrowserSessionOptions &options)
{
    CHECK_SESSION(QDir().mkdir(options.persistentStoragePath));
    QLockFile oldLock(options.persistentStoragePath + "/session.lock");
    CHECK_SESSION(oldLock.tryLock(0));
    BrowserWidget rejected(options);
    CHECK_SESSION(!rejected.activeView());
    CHECK_SESSION(rejected.sessionError().contains("Could not acquire"));

    oldLock.unlock();
    BrowserWidget converted(options);
    CHECK_SESSION(converted.activeView());
    CHECK_SESSION(converted.sessionError().isEmpty());
    CHECK_SESSION(!oldLock.tryLock(0));
    return 0;
}

int main(int argc, char **argv)
{
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QApplication application(argc, argv);
    BrowserSessionOptions options;
    options.contextId = "private-context-a";

    const auto arguments = application.arguments();
    if (arguments.size() == 3) {
        const QString mode = arguments.at(1);
        options.persistentStoragePath = arguments.at(2);
        if (mode == "--restricted") {
            options.allowExtensionInstallation = false;
            BrowserWidget restricted(options);
            CHECK_SESSION(restricted.activeView());
            CHECK_SESSION(!BrowserExtensionStore::forProfile(restricted.activeView()->page()->profile()));
            CHECK_SESSION(restricted.saveSession());
            return 0;
        }

        if (mode == "--hold")
            return holdSession(options);
        if (mode == "--upgrade-preview")
            return upgradePreview(options);

        BrowserWidget browser(options);
        if (mode == "--expect-locked") {
            CHECK_SESSION(!browser.activeView());
            CHECK_SESSION(browser.sessionError().contains("Could not acquire"));
        } else if (mode == "--restore") {
            CHECK_SESSION(browser.activeView());
            CHECK_SESSION(browser.sessionError().isEmpty());
            CHECK_SESSION(browser.findChildren<QWebEngineView *>().size() == 2);
            CHECK_SESSION(browser.saveSession());
        } else {
            CHECK_SESSION(mode == "--oversized-state");
            CHECK_SESSION(browser.activeView());
            CHECK_SESSION(!browser.sessionError().isEmpty());
            CHECK_SESSION(browser.findChildren<QWebEngineView *>().size() == 1);
        }
        return 0;
    }

    QTemporaryDir storage;
    CHECK_SESSION(storage.isValid());
    options.persistentStoragePath = storage.path() + "/a";
    const QString program = QCoreApplication::applicationFilePath();
    QProcess owner;
    owner.setProcessChannelMode(QProcess::ForwardedErrorChannel);
    owner.start(program, {"--hold", options.persistentStoragePath});
    CHECK_SESSION(owner.waitForStarted(15000));
    const QDeadlineTimer deadline(15000);
    QByteArray output;
    while (owner.waitForReadyRead(deadline.remainingTime())) {
        output += owner.readAllStandardOutput();
        if (output.contains("profile-closed"))
            break;
    }
    CHECK_SESSION(output.contains("profile-closed"));

    QProcess contender;
    contender.start(program, {"--expect-locked", options.persistentStoragePath});
    CHECK_SESSION(waitForChild(contender));
    owner.closeWriteChannel();
    CHECK_SESSION(waitForChild(owner));

    // The same path can be acquired directly after the owning process exits.
    QProcess restarted;
    restarted.start(program, {"--restore", options.persistentStoragePath});
    CHECK_SESSION(waitForChild(restarted));

    {
        auto wrong = options;
        wrong.contextId = "wrong-context";
        BrowserWidget rejected(wrong);
        CHECK_SESSION(!rejected.activeView());
        CHECK_SESSION(rejected.sessionError().contains("belongs to a different or invalid context"));
    }
    QFile state(options.persistentStoragePath + "/session.json");
    CHECK_SESSION(state.open(QIODevice::WriteOnly));
    CHECK_SESSION(state.resize(8 * 1024 * 1024 + 1));
    state.close();
    QProcess bounded;
    bounded.start(program, {"--oversized-state", options.persistentStoragePath});
    CHECK_SESSION(waitForChild(bounded));

    QProcess preview;
    preview.start(program, {"--upgrade-preview", storage.path() + "/preview"});
    CHECK_SESSION(waitForChild(preview));

    for (int attempt = 0; attempt < 2; ++attempt) {
        QProcess restricted;
        restricted.start(program, {"--restricted", storage.filePath("restricted")});
        CHECK_SESSION(waitForChild(restricted));
    }

    {
        auto occupied = options;
        occupied.persistentStoragePath = storage.path() + "/occupied";
        CHECK_SESSION(QDir().mkdir(occupied.persistentStoragePath));
        QWebEngineProfileBuilder builder;
        builder.setPersistentStoragePath(QDir(occupied.persistentStoragePath).canonicalPath() + "/profile");
        builder.setCachePath(QDir(occupied.persistentStoragePath).canonicalPath() + "/cache");
        const std::unique_ptr<QWebEngineProfile> existing(builder.createProfile("ExternalProfile"));
        CHECK_SESSION(existing);

        // Both calls must reach the profile builder even while the first
        // failed widget is still live.
        BrowserWidget first(occupied);
        BrowserWidget retry(occupied);
        CHECK_SESSION(!first.activeView() && !retry.activeView());
        CHECK_SESSION(first.sessionError().contains("Could not create the browser profile"));
        CHECK_SESSION(retry.sessionError() == first.sessionError());
    }
    {
        BrowserWidget temporary;
        CHECK_SESSION(temporary.activeView());
        CHECK_SESSION(temporary.activeView()->page()->profile()->persistentCookiesPolicy()
            == QWebEngineProfile::NoPersistentCookies);
        CHECK_SESSION(temporary.saveSession());
    }
    {
        BrowserSessionOptions restrictedOptions;
        restrictedOptions.contextId = "restricted-native-network";
        restrictedOptions.allowExtensionInstallation = false;
        BrowserWidget restricted(restrictedOptions);
        CHECK_SESSION(restricted.activeView());
        restricted.findChild<QPushButton *>("browserExtensions")->click();
        CHECK_SESSION(!restricted.findChild<BrowserExtensionsDialog *>());
        CHECK_SESSION(restricted.findChild<QLabel *>("browserStatus")->text().contains("not authorized"));
        CHECK_SESSION(restricted.findChild<QPushButton *>("browserInstallExtension")->isHidden());

        BrowserSessionOptions localOptions;
        localOptions.contextId = restrictedOptions.contextId;
        BrowserWidget local(localOptions);
        CHECK_SESSION(local.activeView());
        CHECK_SESSION(BrowserExtensionStore::forProfile(local.activeView()->page()->profile()));
        CHECK_SESSION(!BrowserExtensionStore::forProfile(restricted.activeView()->page()->profile()));

        local.setCanvasPresentationEnabled(true);
        restricted.setCanvasPresentationEnabled(true);
        CHECK_SESSION(!local.moveTabTo(local.activeView(), &restricted));
        CHECK_SESSION(!restricted.moveTabTo(restricted.activeView(), &local));
    }
    return 0;
}
