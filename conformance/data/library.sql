create table Member (email text unique, name text, phone text optional);
create table Book (isbn text unique, title text, genre text);
create table Loan (
  ref text unique,
  member references Member inverse loans,
  book references Book inverse loans,
  fee int check (fee >= 0),
  returned boolean,
  days int optional
);
create table Review (code text unique, loan references Loan inverse reviews, rating int check (rating >= 1 and rating <= 5));
create table Payment (receipt text unique, member references Member inverse payments, amount int check (amount > 0));
create table Station (code text unique);
create table Ride (
  ticket text unique,
  origin references Station inverse departures,
  destination references Station inverse arrivals,
  minutes int check (minutes > 0),
  fare int check (fare >= 0),
  from origin to destination
);
create table Friend (a references Member, b references Member, between a and b inverse friends, unique (a, b), check (a != b))
