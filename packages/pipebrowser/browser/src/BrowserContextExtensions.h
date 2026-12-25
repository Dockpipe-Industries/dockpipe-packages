#pragma once

#include <QDialog>
#include <QJsonObject>
#include <QTemporaryDir>
#include <QWebEngineProfile>
#include <memory>

#include "BrowserExtensionStore.h"

#if QT_CONFIG(webengine_extensions)
class QLabel;
class QListWidget;
class QPushButton;

QString extensionPermissions(const QString &path, QString *error);

// A restricted session can run reviewed local snapshots, never the local
// catalog itself. The host supplies the private context and owns its lifetime.
class BrowserContextExtensions final : public QDialog {
    Q_OBJECT
public:
    BrowserContextExtensions(QWebEngineProfile *profile,
        const QString &storage,
        const QString &context,
        QWidget *parent);
    void refresh();

signals:
    void openUrl(const QUrl &url);

private:
    void review(const QString &id);
    void revoke(const QString &id);
    void restore();
    void checkCatalog();
    bool save(const QJsonObject &grants);
    void activate(const QString &id, const std::shared_ptr<QTemporaryDir> &copy);

    QWebEngineProfile *m_profile;
    QString m_file;
    QString m_context;
    BrowserExtensionStore m_catalog;
    QJsonObject m_grants;
    QHash<QString, std::shared_ptr<QTemporaryDir>> m_copies;
    QListWidget *m_list;
    QLabel *m_status;
    QPushButton *m_toggle;
    QPushButton *m_open;
};
#endif
