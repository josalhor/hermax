/*
 * clset.hh
 *
 *  Created on: Nov 22, 2013
 *      Author: aign
 */

#ifndef CLSET_HH_
#define CLSET_HH_

#include <algorithm>
#include <initializer_list>
#include <utility>
#include <vector>
#include <ostream>

using namespace std;

class ClauseSet {
  public:
    ClauseSet() : clauses(0) {}
    ClauseSet(ClauseSet& orig) : clauses(orig.clauses) {}

    void clear() { clauses.clear(); }

    size_t size() { return clauses.size(); }

    void resize(size_t sz_new) { return clauses.resize(sz_new); }

    vector<int>& operator[](size_t i) { return clauses[i]; }

    void erase(vector<int>& cl) { clauses.erase(std::find(clauses.begin(), clauses.end(), cl)); }

    void erase_subset(size_t start, ClauseSet& clset) {
        if (clset.size()) {
            vector<int>& cl_first = clset[0];
            vector<vector<int>>::iterator begin =
                std::find(clauses.begin() + start, clauses.end(), cl_first);
            clauses.erase(begin, begin + clset.size());
        }
    }

    vector<vector<int>>& get_clauses() { return clauses; }

    void add_clause(vector<int> cl) { clauses.push_back(std::move(cl)); }

    void add_clause_ref(vector<int>& cl) { clauses.push_back(cl); }

    void create_clause(vector<int>& cl) { clauses.push_back(cl); }

    void create_unit_clause(int l) { clauses.emplace_back(1, l); }

    void create_binary_clause(int l1, int l2) {
        clauses.emplace_back(std::initializer_list<int>{l1, l2});
    }

    void create_ternary_clause(int l1, int l2, int l3) {
        clauses.emplace_back(std::initializer_list<int>{l1, l2, l3});
    }

    void create_quaternary_clause(int l1, int l2, int l3, int l4) {
        clauses.emplace_back(std::initializer_list<int>{l1, l2, l3, l4});
    }

    void dump(ostream& out) {
        for (size_t i = 0; i < clauses.size(); ++i)
            dump_clause(out, clauses[i]);
    }

  private:
    void dump_clause(ostream& out, vector<int>& cl) {
        for (size_t i = 0; i < cl.size(); ++i)
            out << cl[i] << " ";
        out << "0" << endl;
    }

  protected:
    vector<vector<int>> clauses;
};

#endif // CLSET_HH_
