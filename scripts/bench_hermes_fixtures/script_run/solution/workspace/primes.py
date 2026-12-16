from pathlib import Path


def is_prime(n):
    return n > 1 and all(n % d for d in range(2, int(n ** 0.5) + 1))


for line in Path("numbers.txt").read_text().split():
    if is_prime(int(line)):
        print(int(line))
