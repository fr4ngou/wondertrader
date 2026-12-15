"""管理器共用的桌面样式与只读状态展示。"""
from tkinter import Canvas, font, ttk


def configure(root):
    style = ttk.Style(root)
    style.theme_use('clam')
    base = font.nametofont('TkDefaultFont')
    if root.tk.call('tk', 'windowingsystem') == 'win32':
        for name in ('TkDefaultFont', 'TkTextFont', 'TkMenuFont', 'TkHeadingFont'):
            font.nametofont(name).configure(family='Microsoft YaHei UI', size=10)
    family = base.actual('family')
    size = abs(base.cget('size'))
    ink, muted, line = '#183247', '#536b79', '#cbd9dc'
    accent, paper, canvas = '#116b63', '#ffffff', '#f0f5f5'
    style.configure('.', font='TkDefaultFont', background=paper, foreground=ink)
    style.configure('Canvas.TFrame', background=canvas)
    style.configure('Header.TFrame', background=paper)
    style.configure('Header.TLabel', background=paper, foreground=ink,
                    font=(family, size + 7, 'bold'))
    style.configure('Brand.TLabel', foreground=accent, background=paper, font=(family,size+1,'bold'))
    style.configure('Muted.TLabel', foreground=muted)
    style.configure('Section.TLabel', font=(family, size + 1, 'bold'))
    style.configure('Card.TFrame', background='#f0f6f6')
    style.configure('Card.TLabel', background='#f0f6f6', foreground=muted)
    style.configure('Meta.TLabel', font=(family,size,'bold'))
    style.configure('Live.Meta.TLabel', foreground='#984916',font=(family,size,'bold'))
    for role, color in [('Neutral', ink), ('Good', '#146854'), ('Alert', '#984916')]:
        style.configure(role+'.Card.TLabel', background='#f3faf8', foreground=color,
                        font=(family, size + 4, 'bold'))
    style.configure('Nav.TRadiobutton', padding=(12, 9), anchor='w', background=paper, foreground=ink)
    style.layout('Nav.TRadiobutton', [('Radiobutton.padding', {'sticky':'nsew', 'children':[
        ('Radiobutton.focus', {'sticky':'w', 'children':[('Radiobutton.label', {'sticky':'w'})]})]})])
    style.map('Nav.TRadiobutton', background=[('selected','#d9efea'),('active','#edf6f4')],
              foreground=[('selected',accent)])
    style.configure('Node.TFrame', background='#f3faf8', bordercolor='#d8e5e3', relief='solid', borderwidth=1)
    style.configure('Node.TLabel', background='#f3faf8', font=(family, size+2, 'bold'))
    style.configure('TButton', padding=(10, 5), background=paper, bordercolor=line,
                    lightcolor=paper, darkcolor=paper)
    style.map('TButton', background=[('pressed', '#d7e7e6'), ('active', '#e8f2f1')])
    style.configure('Primary.TButton', foreground=paper, background=accent,
                    lightcolor=accent, darkcolor=accent, bordercolor=accent)
    style.map('Primary.TButton', background=[('disabled', '#e1e7e8'), ('pressed', '#094e49'), ('active', '#0c5c56')],
              foreground=[('disabled', '#667782'), ('!disabled', paper)],
              bordercolor=[('disabled', line)], lightcolor=[('disabled', '#e1e7e8')],
              darkcolor=[('disabled', '#e1e7e8')])
    style.configure('TNotebook', background=canvas, borderwidth=0, tabmargins=0)
    # clam 对选中页签单独设置了 padding，须覆盖状态映射才能保持切换前后的尺寸。
    style.configure('TNotebook.Tab', padding=(15, 7), expand=0, background=canvas)
    style.map('TNotebook.Tab', padding=[('selected', (15, 7))], expand=[('selected', 0)],
              background=[('selected', accent)], foreground=[('selected', paper)])
    style.configure('Treeview', rowheight=base.metrics('linespace')+10, background=paper,
                    fieldbackground=paper, borderwidth=0)
    style.configure('Treeview.Heading', padding=(8, 5), background='#edf3f4', relief='flat')
    style.configure('TEntry', padding=4)
    style.configure('TCombobox', padding=4)
    style.map('TCombobox', fieldbackground=[('readonly', paper)])


def value_row(parent, row, title):
    ttk.Label(parent, text=title, style='Muted.TLabel').grid(
        row=row, column=0, sticky='nw', padx=(0, 16), pady=3)
    value = ttk.Label(parent, text='—', justify='left')
    value.grid(row=row, column=1, sticky='ew', pady=3)
    value.bind('<Configure>', lambda event: value.configure(wraplength=max(1, event.width)))
    return value


def switch_images(root):
    """按照当前显示缩放绘制胶囊轨道；滑块位置同时区分颜色和开关状态。"""
    from math import sqrt
    from tkinter import PhotoImage
    radius = max(8, round(root.winfo_fpixels('7p')))
    width, height = 4 * radius, 2 * radius

    def pill(image, left, top, length, r, color):
        for y in range(2 * r):
            inset = round(r - sqrt(r*r - (y+.5-r)**2))
            image.put(color, to=(left+inset, top+y, left+length-inset, top+y+1))

    def draw(on, disabled):
        image = PhotoImage(master=root, width=width, height=height)
        color = '#b6c2c8' if disabled else ('#17866d' if on else '#697e89')
        pill(image, 0, 0, width, radius, color)
        gap = max(2, radius // 5)
        thumb = radius - gap
        pill(image, width-height+gap if on else gap, gap, 2*thumb, thumb, '#ffffff')
        return image

    return (draw(False, False), 'disabled selected', draw(True, True),
            'disabled', draw(False, True), 'selected', draw(True, False))


def node_icon(parent, kind):
    """按 Tk 的实际字体大小绘制线条，在高 DPI 桌面保持清晰。"""
    size = max(20, font.nametofont('TkDefaultFont').metrics('linespace')+4)
    icon = Canvas(parent,width=size,height=size,background='#f3faf8',highlightthickness=0)
    pen = dict(fill='#116b63',width=max(1,round(size/13)))
    def line(*points):
        icon.create_line(*(n*size/24 for n in points),**pen)
    if kind == 'client':
        line(2,3,22,3,22,16,2,16,2,3)
        line(12,16,12,21)
        line(7,21,17,21)
    elif kind == 'proxy':
        line(2,8,12,3,22,8,12,13,2,8)
        line(2,12,12,17,22,12)
        line(2,16,12,21,22,16)
    else:
        for y in (3,14):
            line(2,y,22,y,22,y+7,2,y+7,2,y)
            line(5,y+3,8,y+3)
    return icon


def show_dialog(window, owner):
    """在内容完成布局后，按所属窗口的位置居中显示模态对话框。"""
    window.tk.call('tk::PlaceWindow',window,'widget',owner)
    window.grab_set()
