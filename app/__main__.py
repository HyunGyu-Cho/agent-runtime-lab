from app.runtime.agent import run


def main():
    service = input("Enter service name: ")

    result = run(service)

    print(result)


if __name__ == "__main__":
    main()