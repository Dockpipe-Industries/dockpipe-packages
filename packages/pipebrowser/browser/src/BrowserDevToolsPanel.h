#pragma once

#include <QDialog>
#include <QPointer>
#include <functional>

class QSplitter;
class QWebEnginePage;
class QPushButton;

// Owned by the tab splitter even when presented as a separate window.
class BrowserDevToolsPanel final : public QDialog {
public:
    BrowserDevToolsPanel(QSplitter *splitter,
        QWebEnginePage *inspected,
        const std::function<void(QWebEnginePage *)> &configurePage);

private:
    void toggleDock();

    QPointer<QSplitter> m_splitter;
    QPointer<QWebEnginePage> m_inspected;
    QPushButton *m_dockButton = nullptr;
    bool m_undocked = false;
};
