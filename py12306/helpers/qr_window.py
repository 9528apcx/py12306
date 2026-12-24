"""Local Windows viewer. Images arrive only via the parent process pipe."""
import queue
import sys
import threading
import tkinter as tk


def main():
    messages = queue.Queue()
    root = tk.Tk()
    root.title('铁路 12306 · 扫码登录')
    root.resizable(False, False)
    root.configure(bg='white', padx=26, pady=20)
    root.attributes('-topmost', True)
    root.after(6000, lambda: root.attributes('-topmost', False))
    label = tk.Label(root, bg='white', fg='#183756', font=('Microsoft YaHei UI', 13))
    label.pack()
    image = tk.Label(root, bg='white')
    image.pack(pady=16)
    tk.Label(root, text='仅登录和核对乘客信息，请在手机上确认', bg='white',
             fg='#445566', font=('Microsoft YaHei UI', 10)).pack()

    def read():
        for line in sys.stdin:
            messages.put(line.strip())
        messages.put('close')

    def update():
        while not messages.empty():
            data = messages.get()
            if data == 'close':
                root.destroy()
                return
            if data == 'confirm':
                label.configure(text='扫码成功，请在手机上确认登录')
                continue
            if data == 'expired':
                image.configure(image='')
                label.configure(text='二维码已过期，正在刷新')
                continue
            photo = tk.PhotoImage(data=data)
            image.photo = photo.zoom(max(1, 420 // photo.width()))
            image.configure(image=image.photo)
            label.configure(text='请用铁路 12306 App 扫码')
        root.after(150, update)

    threading.Thread(target=read, daemon=True).start()
    update()
    root.mainloop()


if __name__ == '__main__':
    main()
