export type Contact = { phoneNumber: string; email: string };

/** KG이니시스는 이메일에 @와 . 말고 다른 기호를 받지 않는다. 잘못 적었으면 null. */
export function readContact(phone: string, email: string): Contact | null {
    const phoneNumber = phone.replace(/\D/g, '');
    const address = email.trim();
    return /^01\d{8,9}$/.test(phoneNumber) &&
        /^[A-Za-z0-9.]+@[A-Za-z0-9.]+\.[A-Za-z]{2,}$/.test(address)
        ? { phoneNumber, email: address }
        : null;
}
