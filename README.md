# pairwise-contact-permission-invite

## 领域

应用开发

## 主题

通讯录授权与邀请

## 说明

首屏按引导、拒绝按跳转、号码按归一。

## 目录

- `mobile/__init__.py`
- `mobile/contact.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_contact.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
