#include "BrowserWidget.h"

#include <QApplication>
#include <QSslCertificate>
#include <QWebEnginePage>
#include <QWebEngineProfile>
#include <QWebEngineView>
#include <cstdio>

#define CHECK_TRUST(expression) \
    do { \
        if (!(expression)) { \
            std::fprintf(stderr, "Trust check failed at line %d: %s\n", __LINE__, #expression); \
            return 1; \
        } \
    } while (false)

int main(int argc, char **argv)
{
    QCoreApplication::setAttribute(Qt::AA_ShareOpenGLContexts);
    QApplication application(argc, argv);

    const auto anchors = QSslCertificate::fromPath(QString::fromUtf8(BROWSER_TRUST_FIXTURE));
    CHECK_TRUST(anchors.size() == 1);

    BrowserSessionOptions options;
    options.contextId = QStringLiteral("approved-trust");
    options.additionalTrustedCertificates = anchors;
    BrowserWidget trusted(options);
    CHECK_TRUST(trusted.activeView());
    CHECK_TRUST(trusted.activeView()->page()->profile()->additionalTrustedCertificates() == anchors);

    BrowserWidget isolated;
    CHECK_TRUST(isolated.activeView());
    CHECK_TRUST(isolated.activeView()->page()->profile()->additionalTrustedCertificates().isEmpty());
    CHECK_TRUST(isolated.activeView()->page()->profile() != trusted.activeView()->page()->profile());

    BrowserSessionOptions invalid;
    invalid.additionalTrustedCertificates.append(QSslCertificate());
    BrowserWidget invalidBrowser(invalid);
    CHECK_TRUST(!invalidBrowser.activeView() && !invalidBrowser.sessionError().isEmpty());

    invalid.additionalTrustedCertificates = QList<QSslCertificate>(1025, anchors.first());
    BrowserWidget oversized(invalid);
    CHECK_TRUST(!oversized.activeView() && !oversized.sessionError().isEmpty());

    return 0;
}
