import random
import string

def generate_password(length=12, use_digits=True, use_symbols=True):
    """Generates a random password.

    Args:
        length: The desired length of the password.
        use_digits: Whether to include digits in the password.
        use_symbols: Whether to include symbols in the password.

    Returns:
        A randomly generated password string.
    """

    characters = string.ascii_letters  # Includes uppercase and lowercase letters

    if use_digits:
        characters += string.digits
    if use_symbols:
        characters += string.punctuation

    if not characters:
        return "Error: No character set selected."

    password = ''.join(random.choice(characters) for _ in range(length))
    return password

if __name__ == "__main__":
    password_length = int(input("Enter desired password length: "))
    include_digits = input("Include digits? (y/n): ").lower() == 'y'
    include_symbols = input("Include symbols? (y/n): ").lower() == 'y'

    password = generate_password(password_length, include_digits, include_symbols)
    print("Generated password:", password)
