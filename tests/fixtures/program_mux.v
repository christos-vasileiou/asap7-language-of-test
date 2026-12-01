module mux ( o, i1, i2, s );
input i1, i2, s;
output o;
wire   n2;
INVxp33_ASAP7_75t_R U3 ( .A(s), .Y(n2) );
AO22x1_ASAP7_75t_R U4 ( .A1(s), .A2(i2), .B1(n2), .B2(i1), .Y(o) );
endmodule
