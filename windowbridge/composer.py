"""Local attachment drafts and compact model menus."""

import base64
import json
from pathlib import Path

from PySide6.QtCore import QBuffer, QIODevice, QPoint, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QIcon, QImage, QImageReader, QPainter, QPen, QPixmap
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .protect import protect, unprotect


class Picker(QComboBox):
    def __init__(self, title, model=False):
        super().__init__()
        self.caption = title
        self.is_model = model
        self.setAccessibleName(title)
        self.setToolTip(title)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedSize(166 if model else 85, 34)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(
            QColor("#e8eef8" if self.underMouse() or self.hasFocus() else "#f4f6f9")
        )
        p.drawRoundedRect(QRectF(self.rect()), 17, 17)
        p.setPen(QPen(QColor("#4266a2"), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        if self.is_model:
            for y in (11, 15, 19):
                p.drawPolyline(
                    [QPoint(11, y + 2), QPoint(18, y + 5), QPoint(25, y + 2)]
                )
            p.drawPolyline([QPoint(11, 13), QPoint(18, 10), QPoint(25, 13)])
        else:
            for i in range(3):
                p.drawLine(12 + i * 5, 22, 12 + i * 5, 18 - i * 4)
        x = self.width() - 15
        p.setPen(QPen(QColor("#67778d"), 1.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        p.drawPolyline([QPoint(x - 4, 15), QPoint(x, 19), QPoint(x + 4, 15)])
        p.setPen(QColor("#253650"))
        p.drawText(
            31,
            0,
            self.width() - 53,
            34,
            Qt.AlignVCenter | Qt.AlignLeft,
            self.currentText().split(" · ")[0],
        )
        p.end()

    def choice_menu(self):
        menu = QMenu(self)
        menu.setMinimumWidth(232 if self.is_model else 186)
        menu.setCursor(Qt.PointingHandCursor)
        menu.setStyleSheet("""
            QMenu { background:#fff; padding:6px; border:1px solid #dfe5ed; border-radius:12px; }
            QMenu::item { padding:8px 18px 8px 12px; border-radius:7px; color:#253650; }
            QMenu::icon { padding-left:6px }
            QMenu::item:selected {background:#edf3fd;color:#174fb4}
            QMenu::item:disabled {color:#8994a4;font-size:12px}
        """)
        menu.addAction(self.caption).setEnabled(False)
        mark = QPixmap(32, 32)
        mark.fill(Qt.transparent)
        painter = QPainter(mark)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(
            QPen(QColor("#2266d5"), 3.6, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin)
        )
        painter.drawPolyline([QPoint(6, 16), QPoint(13, 23), QPoint(26, 9)])
        painter.end()
        for i in range(self.count()):
            a = menu.addAction(self.itemText(i))
            if i == self.currentIndex():
                a.setIcon(QIcon(mark))
            a.setEnabled(self.model().item(i).isEnabled())
            a.setData(i)
        return menu

    def showPopup(self):
        menu = self.choice_menu()
        pos = self.mapToGlobal(
            QPoint(
                self.width() - menu.sizeHint().width(), -menu.sizeHint().height() - 6
            )
        )
        action = menu.exec(pos)
        if action:
            self.setCurrentIndex(action.data())
        self.hidePopup()
        menu.deleteLater()

    def wheelEvent(self, event):
        event.ignore()


def encode_image(source):
    if isinstance(source, QPixmap):
        source = source.toImage()
    if isinstance(source, QImage):
        image = source
    else:
        path = Path(source)
        if not path.is_file() or path.stat().st_size > 25 * 1024 * 1024:
            raise ValueError("请选择 25 MiB 以内的本地图片。")
        reader = QImageReader(str(path))
        reader.setAutoTransform(True)
        size = reader.size()
        if (
            bytes(reader.format()).lower()
            not in (b"jpeg", b"jpg", b"png", b"webp", b"bmp")
            or not size.isValid()
            or size.width() * size.height() > 40000000
        ):
            raise ValueError("请选择 4000 万像素以内的 PNG、JPEG、WebP 或 BMP 图片。")
        image = reader.read()
    if image.isNull() or image.width() * image.height() > 40000000:
        raise ValueError("无法读取图片，或分辨率过高。")
    for length, quality in (
        (1600, 86),
        (1440, 77),
        (1200, 70),
        (960, 64),
        (720, 55),
        (512, 45),
    ):
        size = image.size()
        if max(size.width(), size.height()) > length:
            size.scale(length, length, Qt.KeepAspectRatio)
            size = size.expandedTo(QSize(1, 1))
        clean = QImage(size, QImage.Format_RGB32)
        clean.fill(Qt.white)
        painter = QPainter(clean)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        painter.drawImage(clean.rect(), image)
        painter.end()
        buf = QBuffer()
        buf.open(QIODevice.WriteOnly)
        if clean.save(buf, "JPEG", quality) and buf.size() <= 180000:
            return base64.b64encode(bytes(buf.data())).decode("ascii")
    raise ValueError("无法压缩图片，请换一张较小的图片。")


def preview(owner, data):
    # Keep only a thumbnail decoded while browsing long conversations.
    jpeg = base64.b64decode(data)
    buf = QBuffer()
    buf.setData(jpeg)
    buf.open(QIODevice.ReadOnly)
    reader = QImageReader(buf, b"jpeg")
    target = reader.size().scaled(148, 124, Qt.KeepAspectRatio)
    reader.setScaledSize(target.expandedTo(QSize(1, 1)))
    button = QPushButton()
    button.setIcon(QIcon(QPixmap.fromImage(reader.read())))
    button.setIconSize(QSize(74, 62))
    button.setFixedSize(84, 72)
    button.setToolTip("查看发送版本")
    button.setAccessibleName("预览图片")
    button.setCursor(Qt.PointingHandCursor)
    button.setStyleSheet(
        "QPushButton{background:#f2f5f9;border-radius:11px;padding:4px} QPushButton:hover{background:#e5edfc}"
    )

    def open_image():
        pix = QPixmap()
        pix.loadFromData(jpeg, "JPEG")
        dialog = QDialog(owner)
        dialog.setWindowTitle("图片预览")
        view = QLabel()
        view.setPixmap(
            pix.scaled(
                owner.screen().availableGeometry().size() * 0.8,
                Qt.KeepAspectRatio,
                Qt.SmoothTransformation,
            )
            if pix.width() > owner.screen().availableGeometry().width() * 0.8
            or pix.height() > owner.screen().availableGeometry().height() * 0.8
            else pix
        )
        QVBoxLayout(dialog).addWidget(view)
        dialog.exec()
        dialog.deleteLater()

    button.clicked.connect(open_image)
    return button


def files(mime):
    return [
        url.toLocalFile()
        for url in mime.urls()
        if url.isLocalFile() and not url.toLocalFile().startswith(("//", "\\\\"))
    ]


class Attachments:
    def init_images(self, layout):
        self.images = {}
        self.h.db.execute(
            "CREATE TABLE IF NOT EXISTS photos(mid TEXT PRIMARY KEY, data BLOB NOT NULL)"
        )
        self.strip = QWidget()
        self.tiles = QHBoxLayout(self.strip)
        self.tiles.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.strip)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event):
        if files(event.mimeData()) or event.mimeData().hasImage():
            event.acceptProposedAction()

    def dropEvent(self, event):
        if self.insert_media(event.mimeData()):
            event.setDropAction(Qt.CopyAction)
            event.accept()

    def insert_media(self, mime):
        paths = files(mime)
        if paths:
            self.add_images(paths)
        elif mime.hasImage():
            source = mime.imageData()
            if not isinstance(source, (QImage, QPixmap)):
                QMessageBox.warning(
                    self, "无法粘贴", "剪贴板图片格式不受支持，请从本地选择图片。"
                )
                return True
            self.add_images([source])
        else:
            return False
        return True

    def choose_images(self):
        paths, _ = QFileDialog.getOpenFileNames(
            self, "添加图片", "", "图片 (*.jpg *.jpeg *.png *.webp *.bmp)"
        )
        if paths:
            self.add_images(paths)

    def add_images(self, sources):
        try:
            old = self.images.get(self.current, [])
            if len(old) + len(sources) > 3:
                raise ValueError("每条消息最多添加 3 张图片。")
            self.images[self.current] = old + [encode_image(src) for src in sources]
        except ValueError as exc:
            QMessageBox.warning(self, "无法添加", str(exc))
            return
        except OSError:
            QMessageBox.warning(
                self, "无法添加", "无法读取图片，请确认文件仍在本机并允许读取。"
            )
            return
        self.refresh_images()
        self.update_controls()
        self.editor.setFocus()

    def refresh_images(self):
        while self.tiles.count():
            w = self.tiles.takeAt(0).widget()
            if w:
                w.hide()
                w.deleteLater()
        images = self.images.get(self.current, [])
        self.strip.setVisible(bool(images))
        for i, data in enumerate(images):
            tile = preview(self, data)
            self.tiles.addWidget(tile)
            remove = QPushButton("×", tile)
            remove.setGeometry(60, 2, 22, 22)
            remove.setToolTip("移除图片")
            remove.setAccessibleName(f"移除第 {i + 1} 张图片")
            remove.setStyleSheet(
                "QPushButton{background:#24354a;color:white;border-radius:11px;padding:0;text-align:center}"
            )
            remove.clicked.connect(lambda checked=False, n=i: self.remove_image(n))
        self.tiles.addStretch()

    def remove_image(self, n):
        self.images[self.current].pop(n)
        self.refresh_images()
        self.update_controls()

    def save_images(self, mid, images):
        self.h.db.execute(
            "INSERT INTO photos VALUES (?,?)",
            (mid, protect(json.dumps(images).encode())),
        )

    def chat_rows(self, key, gen):
        for side, body, photos in self.h.db.execute(
            """SELECT m.side,m.body,p.data FROM messages m LEFT JOIN photos p ON p.mid=m.mid
               WHERE m.lane=? AND m.generation=? ORDER BY m.rowid""",
            (key, gen),
        ):
            yield (
                side,
                unprotect(body).decode(),
                json.loads(unprotect(photos))
                if photos and side.startswith("我")
                else [],
            )
