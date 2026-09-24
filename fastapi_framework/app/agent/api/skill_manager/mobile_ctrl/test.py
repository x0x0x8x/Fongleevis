import mobile_ctrl_instr as phone

# 1. 查看连接状态
print("=== 连接状态 ===")
status = phone.get_status()
print(status)

# 2. 获取手机状态
print("\n=== 手机状态 ===")
state = phone.get_phone_state()
print(state)

# 3. 截图
print("\n=== 截图 ===")
phone.get_screenshot("test.png")

# 4. 点击屏幕中心 (x=720, y=1520)
print("\n=== 点击屏幕中心 ===")
phone.tap(720, 1520)

# 5. 通过文本点击"设置"
print("\n=== 通过文本点击 ===")
phone.tap_by_text("设置")

# 6. 返回键
print("\n=== 返回 ===")
phone.press_back()

# 7. 向上滑动
print("\n=== 向上滑动 ===")
phone.swipe_up()