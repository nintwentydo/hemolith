create table Depot (name text unique, open boolean);

create table Parcel (
  number int unique,
  origin references Depot inverse sent,
  destination references Depot inverse received,
  cost int check (cost >= 0),
  weight decimal(2) optional,
  from origin to destination
);

create table Scan (
  number int unique,
  parcel references Parcel inverse scans
)
