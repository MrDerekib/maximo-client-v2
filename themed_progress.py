"""Native themed progress with readable text over both the fill and the track."""
from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QPainter, QPalette
from PySide6.QtWidgets import QProgressBar, QProgressDialog, QStyle, QStyleOptionProgressBar


class ThemedProgressBar(QProgressBar):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self.setAlignment(Qt.AlignCenter)

    def paintEvent(self,event):
        if self.orientation()!=Qt.Horizontal:
            return super().paintEvent(event)
        option=QStyleOptionProgressBar();self.initStyleOption(option)
        show_text=option.textVisible
        option.textVisible=False
        painter=QPainter(self)
        painter.save()
        self.style().drawControl(QStyle.CE_ProgressBar,option,painter,self)
        painter.restore()
        if show_text and self.maximum()>self.minimum():
            alignment=self.alignment()|Qt.AlignVCenter
            painter.setPen(self.palette().color(QPalette.Text))
            painter.drawText(self.rect(),alignment,self.text())
            contents=QRectF(self.style().subElementRect(QStyle.SE_ProgressBarContents,option,self))
            fraction=max(0,min(1,(self.value()-self.minimum())/(self.maximum()-self.minimum())))
            width=contents.width()*fraction
            from_right=(self.layoutDirection()==Qt.RightToLeft)^self.invertedAppearance()
            if from_right:contents.setLeft(contents.right()-width)
            else:contents.setWidth(width)
            painter.setClipRect(contents)
            painter.setPen(self.palette().color(QPalette.HighlightedText))
            painter.drawText(self.rect(),alignment,self.text())
        painter.end()


class ThemedProgressDialog(QProgressDialog):
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        bar=ThemedProgressBar(self)
        bar.setRange(self.minimum(),self.maximum())
        bar.setValue(self.value())
        self.setBar(bar)
