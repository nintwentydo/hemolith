create table Customer (email text unique, name text, phone text optional);
create table Product (name text unique, stock int check (stock >= 0));
create table Purchase (
  number int unique,
  customer references Customer inverse orders,
  status enum('open', 'paid', 'cancelled') default 'open',
  shipping int check (shipping >= 0)
);
create table Line (
  number int unique,
  order references Purchase inverse lines,
  product references Product inverse lines,
  qty int check (qty > 0),
  price int check (price >= 0)
);
create table Person (handle text unique);
create table Knows (
  a references Person,
  b references Person,
  since int optional,
  between a and b inverse friends,
  unique (a, b)
)
