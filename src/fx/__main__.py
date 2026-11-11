from .cli import main

if __name__ == "__main__":      # 多進程（spawn）的子進程會重新導入主模塊，不能在導入時就運行
    main()
